"""Bridge state conversion, diffing, resync evaluation, and episode synchronization."""

from __future__ import annotations

from dataclasses import dataclass
from decimal import Decimal
from typing import Literal

from copytradeaster.bridge.protocol import BridgeEventPayload, BridgePositionPayload
from copytradeaster.domain.models import (
    PositionKey,
    PositionState,
    PosSide,
    ProtectiveOrder,
    Side,
)
from copytradeaster.logging_utils import get_logger
from copytradeaster.storage.repositories import CopyTradeRepo

log = get_logger(__name__)
_EPISODE_RESET_EVENT_TYPES = frozenset({"closed", "reversed"})


@dataclass(frozen=True, slots=True)
class BridgeApplyResult:
    """Outcome of applying one ``BridgeMasterStatePayload``."""

    status: Literal["applied", "duplicate"]
    epoch: str
    seq: int
    active_positions: int
    changed_symbols: frozenset[str]
    is_initial: bool = False
    recovered_from_stale: bool = False


@dataclass(frozen=True, slots=True)
class BridgeHeartbeatResult:
    """Outcome of applying one ``BridgeHeartbeatPayload``."""

    epoch: str
    seq: int
    bridge_stale: bool
    last_seq: int
    active_positions: int
    stream_is_live: bool
    recovered_from_stale: bool = False


@dataclass(frozen=True, slots=True)
class BridgeHealthStatus:
    """Read-only bridge health snapshot for ``GET /bridge/v1/health``."""

    has_initial_state: bool
    bridge_stale: bool
    epoch: str | None
    last_seq: int
    stream_is_live: bool
    active_positions: int


def to_position_state(item: BridgePositionPayload) -> tuple[PositionKey, PositionState]:
    pos_side = PosSide.LONG if item.pos_side == "LONG" else PosSide.SHORT
    key = PositionKey(symbol=item.symbol, pos_side=pos_side)
    signed_qty = item.qty if pos_side == PosSide.LONG else -item.qty
    close_side = Side.SELL if pos_side == PosSide.LONG else Side.BUY
    stop = (
        ProtectiveOrder(
            client_order_id=f"bridge-sl-{item.symbol}-{pos_side.value}",
            order_id=0,
            type="STOP_MARKET",
            side=close_side,
            stop_price=item.sl_price,
            reduce_only=False,
            close_position=True,
            working_type="MARK_PRICE",
        )
        if item.sl_price is not None
        else None
    )
    take_profit = (
        ProtectiveOrder(
            client_order_id=f"bridge-tp-{item.symbol}-{pos_side.value}",
            order_id=0,
            type="TAKE_PROFIT_MARKET",
            side=close_side,
            stop_price=item.tp_price,
            reduce_only=False,
            close_position=True,
            working_type="MARK_PRICE",
        )
        if item.tp_price is not None
        else None
    )
    pos = PositionState(
        key=key,
        qty=signed_qty,
        entry_price=item.entry_price,
        leverage=item.leverage,
        mark_price=item.mark_price,
        liquidation_price=item.est_liq_price if item.est_liq_price is not None else Decimal(0),
        stop=stop,
        take_profit=take_profit,
        margin_type=item.margin_type,
        isolated_margin=item.margin_usdt,
        isolated_wallet=item.margin_usdt,
        deposit_share=item.deposit_share,
    )
    return key, pos


def position_equal(a: PositionState, b: PositionState) -> bool:
    return (
        a.key == b.key
        and a.qty == b.qty
        and a.entry_price == b.entry_price
        and a.mark_price == b.mark_price
        and a.leverage == b.leverage
        and a.liquidation_price == b.liquidation_price
        and a.margin_type == b.margin_type
        and a.isolated_margin == b.isolated_margin
        and a.isolated_wallet == b.isolated_wallet
        and a.deposit_share == b.deposit_share
        and (a.stop.stop_price if a.stop else None) == (b.stop.stop_price if b.stop else None)
        and (a.take_profit.stop_price if a.take_profit else None)
        == (b.take_profit.stop_price if b.take_profit else None)
    )


def diff_changed_symbols(
    prev_positions: dict[PositionKey, PositionState],
    next_positions: dict[PositionKey, PositionState],
    *,
    prev_equity: Decimal | None,
    next_equity: Decimal | None,
    events: list[BridgeEventPayload],
) -> frozenset[str]:
    changed: set[str] = set()
    for key in set(prev_positions) | set(next_positions):
        old, new = prev_positions.get(key), next_positions.get(key)
        if old is None or new is None or not position_equal(old, new):
            changed.add(key.symbol)
    if prev_equity != next_equity:
        for key, pos in next_positions.items():
            if pos.qty != 0 and pos.deposit_share is None:
                changed.add(key.symbol)
    for ev in events:
        if ev.symbol:
            changed.add(ev.symbol)
    return frozenset(changed)


def reset_keys_from_events(events: list[BridgeEventPayload]) -> set[PositionKey]:
    reset_keys: set[PositionKey] = set()
    for ev in events:
        if ev.event_type.strip().lower() in _EPISODE_RESET_EVENT_TYPES:
            pos_side = PosSide.LONG if ev.pos_side == "LONG" else PosSide.SHORT
            reset_keys.add(PositionKey(symbol=ev.symbol, pos_side=pos_side))
    return reset_keys


def evaluate_resync_status(
    *,
    resync_required: bool,
    current_epoch: str | None,
    expected_epoch: str | None,
    expected_seq: int | None,
    expected_active: int | None,
    allow_same_seq: bool,
    payload_epoch: str,
    payload_seq: int,
    next_active_count: int,
    next_is_scrolled: bool,
) -> tuple[bool, bool]:
    """Return ``(still_needs_resync, allow_same_seq_retry)`` after projecting a state frame."""
    if not resync_required:
        return False, allow_same_seq
    superseded = (
        current_epoch is not None
        and payload_epoch != current_epoch
        and payload_epoch != expected_epoch
    )
    if superseded:
        return False, allow_same_seq
    epoch_ok = expected_epoch is None or payload_epoch == expected_epoch
    seq_ok = expected_seq is None or payload_seq >= expected_seq
    if expected_active is None or (expected_seq is not None and payload_seq > expected_seq):
        active_ok = True
    elif next_is_scrolled:
        active_ok = next_active_count <= expected_active
    else:
        active_ok = next_active_count == expected_active
    still_needed = not (epoch_ok and seq_ok and active_ok)
    next_same_seq = (
        True if (still_needed and epoch_ok and seq_ok and not active_ok) else allow_same_seq
    )
    return still_needed, next_same_seq


async def sync_episodes(
    trades: CopyTradeRepo,
    positions: dict[PositionKey, PositionState],
    *,
    close_missing: bool,
    reset_keys: set[PositionKey],
    close_keys: set[PositionKey] | None = None,
) -> None:
    """Keep ``copy_trades`` episodes aligned with ``MasterProjector`` invariants."""
    held_keys = {key for key, pos in positions.items() if pos.qty != 0}
    seen: set[tuple[str, str]] = {(key.symbol, key.pos_side.value) for key in held_keys}

    for key in sorted(held_keys, key=lambda k: (k.symbol, k.pos_side.value)):
        pos = positions[key]
        pos_sign = 1 if pos.qty > 0 else -1
        active = await trades.active_trade(key.symbol, key.pos_side.value)
        if active is not None:
            if key in reset_keys:
                await trades.close_trade(int(active["trade_id"]))
                log.info(
                    "bridge reset %s %s: closed episode %s",
                    key.symbol,
                    key.pos_side.value,
                    active["trade_id"],
                )
                active = None
            else:
                try:
                    active_dir = int(active["direction"])
                except (KeyError, IndexError, TypeError, ValueError):
                    active_dir = 0
                if active_dir == 0:
                    await trades.set_direction(int(active["trade_id"]), pos_sign)
                    active_dir = pos_sign
                if active_dir != 0 and active_dir != pos_sign:
                    await trades.close_trade(int(active["trade_id"]))
                    log.info(
                        "bridge flipped %s %s: closed episode %s (dir=%s -> %s)",
                        key.symbol,
                        key.pos_side.value,
                        active["trade_id"],
                        active_dir,
                        pos_sign,
                    )
                    active = None
        if active is None:
            trade_id = await trades.open_trade(
                key.symbol, key.pos_side.value, None, direction=pos_sign
            )
            log.info("bridge opened %s %s (trade_id=%s)", key.symbol, key.pos_side.value, trade_id)

    if close_keys:
        for key in sorted(close_keys - held_keys, key=lambda k: (k.symbol, k.pos_side.value)):
            active = await trades.active_trade(key.symbol, key.pos_side.value)
            if active is not None:
                await trades.close_trade(int(active["trade_id"]))
                log.info(
                    "bridge explicitly closed episode %s (%s %s)",
                    active["trade_id"],
                    key.symbol,
                    key.pos_side.value,
                )

    if close_missing:
        for row in await trades.all_open():
            leg = (str(row["symbol"]), str(row["pos_side"]))
            if leg not in seen:
                await trades.close_trade(int(row["trade_id"]))
                log.info("bridge closed episode %s (%s)", row["trade_id"], leg)


def merge_viewport_positions(
    *,
    stream_is_live: bool,
    is_scrolled: bool,
    new_epoch: bool,
    incoming: dict[PositionKey, PositionState],
    prev_positions: dict[PositionKey, PositionState],
    prev_scrolled_closed: set[PositionKey],
    closed_event_keys: set[PositionKey],
    eff_reset: set[PositionKey],
) -> tuple[
    dict[PositionKey, PositionState],
    bool,
    frozenset[PositionKey] | None,
    set[PositionKey],
    set[PositionKey],
    set[PositionKey],
    bool,
]:
    """Merge incoming positions with scrolled/offline viewport rules."""
    reset_keys = eff_reset & set(incoming)
    if not stream_is_live:
        return dict(incoming), True, frozenset(incoming.keys()), set(), set(), set(), False
    if is_scrolled:
        base_closed = set() if new_epoch else prev_scrolled_closed
        explicit_close = closed_event_keys - set(incoming)
        next_scrolled_closed = (base_closed - set(incoming)) | explicit_close
        next_pos = {
            k: v for k, v in prev_positions.items() if v.qty != 0 and k not in next_scrolled_closed
        }
        next_pos.update(incoming)
        vis = frozenset(incoming.keys()) | frozenset(next_scrolled_closed)
        return next_pos, True, vis, next_scrolled_closed, explicit_close, reset_keys, False
    return dict(incoming), False, None, set(), set(), reset_keys, True


async def project_positions_and_events(
    *,
    payload,
    was_initial: bool,
    new_epoch: bool,
    prev_state,
    prev_scrolled_closed: set[PositionKey],
    staged_ratios: dict[PositionKey, Decimal],
    symbol_aliases,
    known_symbols_provider,
    live_mark_provider,
):
    from copytradeaster.bridge import aliases as _al

    prev_positions = prev_state.positions
    if not payload.stream_is_live and was_initial:
        next_pos = {k: v for k, v in prev_positions.items() if v.qty != 0}
        return (
            [],
            next_pos,
            prev_state.is_scrolled,
            prev_state.visible_keys,
            set(prev_scrolled_closed),
            set(),
            set(),
            False,
        )
    aliased_events = _al.alias_events(payload.events, symbol_aliases, known_symbols_provider)
    closed_event_keys = reset_keys_from_events(aliased_events)
    eff_reset = closed_event_keys if payload.stream_is_live else set()
    marks = await _al.fetch_alias_marks(
        payload.positions,
        symbol_aliases=symbol_aliases,
        known_symbols_provider=known_symbols_provider,
        live_mark_provider=live_mark_provider,
        reset_keys=eff_reset,
        staged_ratios=staged_ratios,
    )
    incoming: dict[PositionKey, PositionState] = {}
    for raw_item in payload.positions:
        item = _al.alias_position(
            raw_item,
            symbol_aliases=symbol_aliases,
            known_symbols_provider=known_symbols_provider,
            prefetched_marks=marks,
            reset_keys=eff_reset,
            staged_ratios=staged_ratios,
        )
        key, pos = to_position_state(item)
        incoming[key] = pos
    merged = merge_viewport_positions(
        stream_is_live=payload.stream_is_live,
        is_scrolled=payload.is_scrolled,
        new_epoch=new_epoch,
        incoming=incoming,
        prev_positions=prev_positions,
        prev_scrolled_closed=prev_scrolled_closed,
        closed_event_keys=closed_event_keys,
        eff_reset=eff_reset,
    )
    return (aliased_events, *merged)
