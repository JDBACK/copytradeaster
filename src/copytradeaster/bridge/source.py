"""Authoritative Signal Bridge MasterState projector and freshness watchdog.

Translates authenticated ``POST /bridge/v1/master-state`` and
``POST /bridge/v1/heartbeat`` payloads into canonical ``MasterState`` /
``MasterDelta`` updates while managing ``copy_trades`` episodes identically to
``MasterProjector`` (enabling ``ExternalCloseGuard`` and history accounting).
"""

from __future__ import annotations

import asyncio
import time
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from decimal import Decimal
from typing import Literal

from copytradeaster.bridge.protocol import (
    BridgeEventPayload,
    BridgeHeartbeatPayload,
    BridgeMasterStatePayload,
    BridgePositionPayload,
)
from copytradeaster.domain.models import (
    PositionKey,
    PositionState,
    PosSide,
    ProtectiveOrder,
    Side,
)
from copytradeaster.logging_utils import get_logger
from copytradeaster.master.projector import MasterDelta, MasterState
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


def _to_position_state(item: BridgePositionPayload) -> tuple[PositionKey, PositionState]:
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


def _position_equal(a: PositionState, b: PositionState) -> bool:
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


def _diff_changed_symbols(
    prev_positions: dict[PositionKey, PositionState],
    next_positions: dict[PositionKey, PositionState],
    *,
    prev_equity: Decimal | None,
    next_equity: Decimal | None,
    events: list[BridgeEventPayload],
) -> frozenset[str]:
    changed: set[str] = set()
    all_keys = set(prev_positions) | set(next_positions)
    for key in all_keys:
        old = prev_positions.get(key)
        new = next_positions.get(key)
        if old is None or new is None or not _position_equal(old, new):
            changed.add(key.symbol)
    if prev_equity != next_equity:
        for key, pos in next_positions.items():
            if pos.qty != 0 and pos.deposit_share is None:
                changed.add(key.symbol)
    for ev in events:
        if ev.symbol:
            changed.add(ev.symbol)
    return frozenset(changed)


def _reset_keys_from_events(events: list[BridgeEventPayload]) -> set[PositionKey]:
    reset_keys: set[PositionKey] = set()
    for ev in events:
        if ev.event_type.strip().lower() in _EPISODE_RESET_EVENT_TYPES:
            pos_side = PosSide.LONG if ev.pos_side == "LONG" else PosSide.SHORT
            reset_keys.add(PositionKey(symbol=ev.symbol, pos_side=pos_side))
    return reset_keys


class SignalBridgeSource:
    """Authoritative ``MasterState`` owner for ``CT_MASTER_SOURCE=signal_bridge``."""

    def __init__(
        self,
        trades: CopyTradeRepo,
        on_delta: Callable[[MasterDelta], Awaitable[None]],
        *,
        stale_seconds: float = 45.0,
        on_state_change: Callable[[MasterState], None] | None = None,
        on_contact: Callable[[bool, bool], Awaitable[None]] | None = None,
        clock: Callable[[], float] = time.monotonic,
        wall_clock_ms: Callable[[], int] | None = None,
    ) -> None:
        if stale_seconds <= 0:
            raise ValueError("stale_seconds must be positive")
        self._trades = trades
        self._on_delta = on_delta
        self._stale_seconds = float(stale_seconds)
        self._on_state_change = on_state_change
        self._on_contact = on_contact
        self._clock = clock
        self._wall_clock_ms = wall_clock_ms or (lambda: int(time.time() * 1000))

        self.state = MasterState()
        self._lock = asyncio.Lock()
        self._epoch: str | None = None
        self._last_seq: int = 0
        self._generation: int = 0
        self._has_initial_state: bool = False
        self._last_contact_monotonic: float | None = None
        self._stream_is_live: bool = False
        self._resync_required: bool = False

    # --- read-only state & health ----------------------------------------------

    @property
    def has_initial_state(self) -> bool:
        return self._has_initial_state

    @property
    def last_contact_monotonic(self) -> float | None:
        return self._last_contact_monotonic

    @property
    def epoch(self) -> str | None:
        return self._epoch

    @property
    def last_seq(self) -> int:
        return self._last_seq

    @property
    def generation(self) -> int:
        return self._generation

    @property
    def stream_is_live(self) -> bool:
        return self._stream_is_live

    @property
    def stale_seconds(self) -> float:
        return self._stale_seconds

    def active_position_count(self) -> int:
        return sum(1 for pos in self.state.positions.values() if pos.qty != 0)

    def is_contact_stale(self, now_mono: float | None = None) -> bool:
        """True when no valid bridge message arrived within ``stale_seconds`` or resync needed."""
        if self._resync_required or self._last_contact_monotonic is None:
            return True
        now = self._clock() if now_mono is None else now_mono
        return (now - self._last_contact_monotonic) > self._stale_seconds

    def is_fresh(self, now_mono: float | None = None) -> bool:
        """True iff initial state was received, no resync is pending, and contact is fresh."""
        if (
            self._resync_required
            or not self._has_initial_state
            or self._last_contact_monotonic is None
        ):
            return False
        now = self._clock() if now_mono is None else now_mono
        return (now - self._last_contact_monotonic) <= self._stale_seconds

    def health(self, now_mono: float | None = None) -> BridgeHealthStatus:
        return BridgeHealthStatus(
            has_initial_state=self._has_initial_state,
            bridge_stale=self.is_contact_stale(now_mono),
            epoch=self._epoch,
            last_seq=self._last_seq,
            stream_is_live=self._stream_is_live,
            active_positions=self.active_position_count(),
        )

    # --- write paths -----------------------------------------------------------

    async def apply_master_state(self, payload: BridgeMasterStatePayload) -> BridgeApplyResult:
        """Apply one validated ``master-state`` frame with epoch/seq dedup & episode sync."""
        pending_delta: MasterDelta | None = None
        notify_contact: tuple[bool, bool] | None = None

        async with self._lock:
            now_mono = self._clock()
            now_ms = self._wall_clock_ms()
            was_fresh = self.is_fresh(now_mono)
            was_initial = self._has_initial_state

            # Same-epoch duplicate/out-of-order: idempotent no-op, still refreshes contact
            # unless a heartbeat mismatch explicitly flagged resync required.
            if (
                not self._resync_required
                and self._epoch is not None
                and payload.epoch == self._epoch
                and payload.seq <= self._last_seq
            ):
                self._last_contact_monotonic = now_mono
                if self._has_initial_state:
                    self.state.event_time = now_ms
                recovered = (not was_fresh) and self.is_fresh(now_mono)
                if recovered:
                    notify_contact = (False, True)
                    pending_delta = MasterDelta(
                        changed_symbols=frozenset({"*"}),
                        state=self.state.snapshot_copy(),
                    )
                result = BridgeApplyResult(
                    status="duplicate",
                    epoch=self._epoch,
                    seq=self._last_seq,
                    active_positions=self.active_position_count(),
                    changed_symbols=frozenset(),
                    is_initial=False,
                    recovered_from_stale=recovered,
                )
            else:
                new_epoch = self._epoch is None or payload.epoch != self._epoch
                next_generation = self._generation + 1 if new_epoch else self._generation

                prev_state = self.state
                prev_positions = prev_state.positions
                prev_equity = prev_state.equity_usdt

                incoming: dict[PositionKey, PositionState] = {}
                for item in payload.positions:
                    key, pos = _to_position_state(item)
                    incoming[key] = pos

                if payload.assets_value_usdt is not None and payload.assets_value_usdt > 0:
                    next_equity: Decimal | None = payload.assets_value_usdt
                else:
                    next_equity = prev_equity

                close_missing_episodes = False
                closed_event_keys = _reset_keys_from_events(payload.events)
                reset_keys = closed_event_keys & set(incoming)
                explicit_close_keys: set[PositionKey] = set()

                if not payload.stream_is_live:
                    # Overnight offline: preserve all active MasterState.positions unchanged
                    # (never close positions just because the Twitch/Kick stream is offline).
                    if was_initial:
                        next_positions = {k: v for k, v in prev_positions.items() if v.qty != 0}
                        next_is_scrolled = prev_state.is_scrolled
                        next_visible_keys = prev_state.visible_keys
                    else:
                        # Initial offline frame after boot: freeze unseen follower legs as
                        # scrolled so an empty offline boot never closes open follower positions.
                        next_positions = dict(incoming)
                        next_is_scrolled = True
                        next_visible_keys = frozenset(incoming.keys())
                    reset_keys = set()
                elif payload.is_scrolled:
                    # Scrolled viewport: freeze previously active unseen positions, upsert
                    # incoming visible positions, and honor explicit closed/reversed events.
                    explicit_close_keys = closed_event_keys - set(incoming)
                    next_positions = {
                        k: v
                        for k, v in prev_positions.items()
                        if v.qty != 0 and k not in explicit_close_keys
                    }
                    next_positions.update(incoming)
                    next_is_scrolled = True
                    next_visible_keys = frozenset(incoming.keys()) | frozenset(explicit_close_keys)
                else:
                    # Unscrolled live frame: incoming positions is complete authoritative truth.
                    next_positions = dict(incoming)
                    next_is_scrolled = False
                    next_visible_keys = None
                    close_missing_episodes = True

                used_margin = sum(
                    (
                        pos.isolated_wallet or Decimal(0)
                        for pos in next_positions.values()
                        if pos.qty != 0
                    ),
                    Decimal(0),
                )
                if next_equity is not None:
                    next_available = max(Decimal(0), next_equity - used_margin)
                else:
                    next_available = prev_state.available_usdt

                next_state = MasterState(
                    available_usdt=next_available,
                    positions=next_positions,
                    event_time=now_ms,
                    generation=next_generation,
                    equity_usdt=next_equity,
                    is_scrolled=next_is_scrolled,
                    visible_keys=next_visible_keys,
                    stream_is_live=payload.stream_is_live,
                )

                await self._sync_episodes(
                    next_positions,
                    close_missing=close_missing_episodes,
                    reset_keys=reset_keys,
                    close_keys=explicit_close_keys,
                )

                # Commit watermark, contact, and projected state atomically ONLY after
                # durable episode sync succeeds so a transient DB error never drops retries.
                self._epoch = payload.epoch
                self._last_seq = payload.seq
                self._generation = next_generation
                self._last_contact_monotonic = now_mono
                self._stream_is_live = payload.stream_is_live
                self._resync_required = False
                self.state = next_state
                self._has_initial_state = True
                if self._on_state_change is not None:
                    self._on_state_change(self.state)

                is_initial = not was_initial
                recovered = was_initial and (not was_fresh) and self.is_fresh(now_mono)
                if is_initial or recovered or new_epoch:
                    changed_symbols = frozenset({"*"})
                else:
                    changed_symbols = _diff_changed_symbols(
                        prev_positions,
                        next_positions,
                        prev_equity=prev_equity,
                        next_equity=next_equity,
                        events=payload.events if payload.stream_is_live else [],
                    )

                if is_initial or recovered:
                    notify_contact = (is_initial, recovered)
                if changed_symbols:
                    pending_delta = MasterDelta(
                        changed_symbols=changed_symbols,
                        state=self.state.snapshot_copy(),
                    )
                result = BridgeApplyResult(
                    status="applied",
                    epoch=self._epoch,
                    seq=self._last_seq,
                    active_positions=self.active_position_count(),
                    changed_symbols=changed_symbols,
                    is_initial=is_initial,
                    recovered_from_stale=recovered,
                )

        # Invoke callbacks outside self._lock so App can transition READY before
        # dispatching MasterDelta and slow followers never block bridge ingestion.
        if notify_contact is not None and self._on_contact is not None:
            await self._on_contact(notify_contact[0], notify_contact[1])
        if pending_delta is not None:
            await self._on_delta(pending_delta)
        return result

    async def apply_heartbeat(self, payload: BridgeHeartbeatPayload) -> BridgeHeartbeatResult:
        """Process one validated ``heartbeat`` frame and refresh bridge liveness."""
        notify_contact: tuple[bool, bool] | None = None
        pending_delta: MasterDelta | None = None

        async with self._lock:
            now_mono = self._clock()
            now_ms = self._wall_clock_ms()
            was_fresh = self.is_fresh(now_mono)

            epoch_mismatch = self._epoch is not None and payload.epoch != self._epoch
            count_mismatch = (
                self._has_initial_state and payload.active_positions != self.active_position_count()
            )
            seq_ahead = (
                self._epoch is not None
                and payload.epoch == self._epoch
                and payload.seq > self._last_seq
            )
            if epoch_mismatch or count_mismatch or seq_ahead:
                self._resync_required = True
                self._stream_is_live = payload.stream_is_live
                if self._has_initial_state:
                    self.state.stream_is_live = payload.stream_is_live
                log.warning(
                    "bridge heartbeat mismatch (epoch=%s/%s seq=%s/%s active=%s/%s); "
                    "marking stale until master-state resync",
                    payload.epoch,
                    self._epoch,
                    payload.seq,
                    self._last_seq,
                    payload.active_positions,
                    self.active_position_count(),
                )
                return BridgeHeartbeatResult(
                    epoch=payload.epoch,
                    seq=payload.seq,
                    bridge_stale=True,
                    last_seq=self._last_seq,
                    active_positions=self.active_position_count(),
                    stream_is_live=self._stream_is_live,
                    recovered_from_stale=False,
                )

            self._last_contact_monotonic = now_mono
            self._stream_is_live = payload.stream_is_live
            if self._has_initial_state:
                self.state.event_time = now_ms
                self.state.stream_is_live = payload.stream_is_live

            recovered = (not was_fresh) and self.is_fresh(now_mono)
            if recovered:
                notify_contact = (False, True)
                pending_delta = MasterDelta(
                    changed_symbols=frozenset({"*"}),
                    state=self.state.snapshot_copy(),
                )
            result = BridgeHeartbeatResult(
                epoch=payload.epoch,
                seq=payload.seq,
                bridge_stale=self.is_contact_stale(now_mono),
                last_seq=self._last_seq,
                active_positions=self.active_position_count(),
                stream_is_live=self._stream_is_live,
                recovered_from_stale=recovered,
            )

        if notify_contact is not None and self._on_contact is not None:
            await self._on_contact(notify_contact[0], notify_contact[1])
        if pending_delta is not None:
            await self._on_delta(pending_delta)
        return result

    async def _sync_episodes(
        self,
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
            active = await self._trades.active_trade(key.symbol, key.pos_side.value)
            if active is not None:
                if key in reset_keys:
                    await self._trades.close_trade(int(active["trade_id"]))
                    log.info(
                        "bridge reset %s %s: closed episode %s",
                        key.symbol,
                        key.pos_side.value,
                        active["trade_id"],
                    )
                    active = None
                else:
                    try:
                        active_direction = int(active["direction"])
                    except (KeyError, IndexError, TypeError, ValueError):
                        active_direction = 0
                    if active_direction == 0:
                        await self._trades.set_direction(int(active["trade_id"]), pos_sign)
                        active_direction = pos_sign
                    if active_direction != 0 and active_direction != pos_sign:
                        await self._trades.close_trade(int(active["trade_id"]))
                        log.info(
                            "bridge flipped %s %s: closed episode %s (dir=%s -> %s)",
                            key.symbol,
                            key.pos_side.value,
                            active["trade_id"],
                            active_direction,
                            pos_sign,
                        )
                        active = None
            if active is None:
                trade_id = await self._trades.open_trade(
                    key.symbol,
                    key.pos_side.value,
                    None,
                    direction=pos_sign,
                )
                log.info(
                    "bridge opened %s %s (trade_id=%s)",
                    key.symbol,
                    key.pos_side.value,
                    trade_id,
                )

        if close_keys:
            for key in sorted(close_keys - held_keys, key=lambda k: (k.symbol, k.pos_side.value)):
                active = await self._trades.active_trade(key.symbol, key.pos_side.value)
                if active is not None:
                    await self._trades.close_trade(int(active["trade_id"]))
                    log.info(
                        "bridge explicitly closed episode %s (%s %s)",
                        active["trade_id"],
                        key.symbol,
                        key.pos_side.value,
                    )

        if close_missing:
            open_rows = await self._trades.all_open()
            for row in open_rows:
                leg = (str(row["symbol"]), str(row["pos_side"]))
                if leg not in seen:
                    await self._trades.close_trade(int(row["trade_id"]))
                    log.info("bridge closed episode %s (%s)", row["trade_id"], leg)


__all__ = [
    "BridgeApplyResult",
    "BridgeHealthStatus",
    "BridgeHeartbeatResult",
    "SignalBridgeSource",
]
