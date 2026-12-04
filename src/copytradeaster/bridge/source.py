"""Authoritative Signal Bridge MasterState projector and freshness watchdog.

Translates authenticated ``POST /bridge/v1/master-state`` and
``POST /bridge/v1/heartbeat`` payloads into canonical ``MasterState`` /
``MasterDelta`` updates while managing ``copy_trades`` episodes identically to
``MasterProjector`` (enabling ``ExternalCloseGuard`` and history accounting).
"""

from __future__ import annotations

import asyncio
import json
import time
from collections.abc import Awaitable, Callable, Collection, Mapping
from dataclasses import dataclass
from decimal import ROUND_HALF_UP, Decimal, InvalidOperation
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
from copytradeaster.storage.repositories import CopyTradeRepo, SettingsRepo

log = get_logger(__name__)

_EPISODE_RESET_EVENT_TYPES = frozenset({"closed", "reversed"})
_ALIAS_RATIO_QUANT = Decimal("0.0001")
_ALIAS_RATIO_MIN_FACTOR = Decimal("0.85")
_ALIAS_RATIO_MAX_FACTOR = Decimal("1.15")
_ALIAS_RATIOS_FLAG_KEY = "bridge_episode_alias_ratios_json"
_MAX_RETIRED_EPOCHS = 64


@dataclass(frozen=True, slots=True)
class BridgeSymbolAlias:
    """Explicit symbol/price alias applied when the source symbol is unlisted on AsterDex."""

    target_symbol: str
    price_divisor: Decimal = Decimal("1")


def parse_bridge_symbol_aliases(raw: str) -> dict[str, BridgeSymbolAlias]:
    """Parse ``SRC:DST[:PRICE_DIVISOR]`` alias rules (e.g. ``SP500USDT:SPYUSDT:10``)."""
    aliases: dict[str, BridgeSymbolAlias] = {}
    text = (raw or "").strip()
    if not text:
        return aliases
    for entry in text.split(","):
        part = entry.strip()
        if not part:
            continue
        fields = [f.strip() for f in part.split(":")]
        if len(fields) not in (2, 3):
            raise ValueError(
                f"invalid CT_BRIDGE_SYMBOL_ALIASES entry {part!r}; "
                "expected SRC:DST or SRC:DST:PRICE_DIVISOR"
            )
        src = fields[0].upper()
        dst = fields[1].upper()
        if not src or not dst or src == dst:
            raise ValueError(f"invalid CT_BRIDGE_SYMBOL_ALIASES symbols in {part!r}")
        if len(fields) == 3:
            try:
                divisor = Decimal(fields[2])
            except InvalidOperation as exc:
                raise ValueError(
                    f"invalid price divisor in CT_BRIDGE_SYMBOL_ALIASES {part!r}"
                ) from exc
            if not divisor.is_finite() or divisor <= 0:
                raise ValueError(
                    f"price divisor must be positive in CT_BRIDGE_SYMBOL_ALIASES {part!r}"
                )
        else:
            divisor = Decimal("1")
        aliases[src] = BridgeSymbolAlias(target_symbol=dst, price_divisor=divisor)
    return aliases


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
        heartbeat_lag_grace_seconds: float = 2.0,
        on_state_change: Callable[[MasterState], None] | None = None,
        on_contact: Callable[[bool, bool], Awaitable[None]] | None = None,
        clock: Callable[[], float] = time.monotonic,
        wall_clock_ms: Callable[[], int] | None = None,
        symbol_aliases: Mapping[str, BridgeSymbolAlias] | None = None,
        known_symbols_provider: Callable[[], Collection[str]] | None = None,
        live_mark_provider: Callable[[str], Awaitable[Decimal | None]] | None = None,
        settings: SettingsRepo | None = None,
    ) -> None:
        if stale_seconds <= 0:
            raise ValueError("stale_seconds must be positive")
        if heartbeat_lag_grace_seconds < 0:
            raise ValueError("heartbeat_lag_grace_seconds must be non-negative")
        self._trades = trades
        if settings is None:
            trades_db = getattr(trades, "db", None)
            self._settings: SettingsRepo | None = (
                SettingsRepo(trades_db) if trades_db is not None else None
            )
        else:
            self._settings = settings
        self._on_delta = on_delta
        self._stale_seconds = float(stale_seconds)
        self._heartbeat_lag_grace_seconds = float(heartbeat_lag_grace_seconds)
        self._on_state_change = on_state_change
        self._on_contact = on_contact
        self._clock = clock
        self._wall_clock_ms = wall_clock_ms or (lambda: int(time.time() * 1000))
        self._symbol_aliases: dict[str, BridgeSymbolAlias] = {
            k.strip().upper(): v for k, v in (symbol_aliases or {}).items()
        }
        self._known_symbols_provider = known_symbols_provider
        self._live_mark_provider = live_mark_provider
        self._episode_alias_ratios: dict[PositionKey, Decimal] = {}
        self._alias_ratios_loaded: bool = False

        self.state = MasterState()
        self._lock = asyncio.Lock()
        self._epoch: str | None = None
        self._last_seq: int = 0
        self._generation: int = 0
        self._has_initial_state: bool = False
        self._last_contact_monotonic: float | None = None
        self._stream_is_live: bool = False
        self._resync_required: bool = False
        self._resync_expected_epoch: str | None = None
        self._resync_expected_seq: int | None = None
        self._resync_allow_same_seq: bool = False
        self._resync_expected_active: int | None = None
        self._retired_epochs: dict[str, None] = {}
        self._pending_hb_ahead: tuple[str, int, float] | None = None
        self._scrolled_closed_keys: set[PositionKey] = set()

    def _retire_epoch(self, epoch: str | None) -> None:
        """Record a superseded publisher epoch so late frames/heartbeats cannot revive it."""
        if not epoch or epoch in self._retired_epochs:
            return
        self._retired_epochs[epoch] = None
        while len(self._retired_epochs) > _MAX_RETIRED_EPOCHS:
            self._retired_epochs.pop(next(iter(self._retired_epochs)))

    def _resolve_alias(self, symbol: str) -> tuple[str, Decimal]:
        sym = symbol.strip().upper()
        alias = self._symbol_aliases.get(sym)
        if alias is None:
            return sym, Decimal("1")
        if self._known_symbols_provider is not None:
            known = {s.strip().upper() for s in self._known_symbols_provider() if s}
            if known:
                if sym in known:
                    return sym, Decimal("1")
                if alias.target_symbol not in known:
                    return sym, Decimal("1")
        return alias.target_symbol, alias.price_divisor

    async def _ensure_alias_ratios_loaded(self) -> None:
        """Lazily restore episode-latched alias ratios for still-open episodes from SQLite."""
        if self._alias_ratios_loaded:
            return
        self._alias_ratios_loaded = True
        if self._settings is None or not self._symbol_aliases:
            return
        try:
            raw = await self._settings.get_flag(_ALIAS_RATIOS_FLAG_KEY)
        except Exception as exc:  # noqa: BLE001
            log.warning("failed loading persisted alias ratios: %s", exc)
            return
        if not raw:
            return
        try:
            parsed = json.loads(raw)
        except (TypeError, ValueError):
            return
        if not isinstance(parsed, dict):
            return
        for raw_key, raw_val in parsed.items():
            if not isinstance(raw_key, str) or ":" not in raw_key:
                continue
            sym, side_str = raw_key.rsplit(":", 1)
            try:
                pos_side = PosSide(side_str)
                ratio = Decimal(str(raw_val))
            except (ValueError, InvalidOperation):
                continue
            if not ratio.is_finite() or ratio <= 0:
                continue
            key = PositionKey(symbol=sym, pos_side=pos_side)
            if key in self._episode_alias_ratios:
                continue
            try:
                active = await self._trades.active_trade(sym, pos_side.value)
            except Exception:  # noqa: BLE001
                active = None
            if active is not None:
                self._episode_alias_ratios[key] = ratio

    async def _persist_alias_ratios(self, ratios: Mapping[PositionKey, Decimal]) -> None:
        if self._settings is None or not self._symbol_aliases:
            return
        payload = {
            f"{k.symbol}:{k.pos_side.value}": format(v, "f")
            for k, v in sorted(ratios.items(), key=lambda kv: (kv[0].symbol, kv[0].pos_side.value))
        }
        await self._settings.set_flag(_ALIAS_RATIOS_FLAG_KEY, json.dumps(payload, sort_keys=True))

    async def _fetch_alias_marks_locked(
        self,
        positions: Collection[BridgePositionPayload],
        *,
        reset_keys: Collection[PositionKey],
        staged_ratios: Mapping[PositionKey, Decimal],
    ) -> dict[str, Decimal]:
        """Fetch live venue mark prices under ``self._lock`` for unlatched/reset aliased targets."""
        if self._live_mark_provider is None or not self._symbol_aliases or not positions:
            return {}
        needed_targets: set[str] = set()
        for item in positions:
            target, _ = self._resolve_alias(item.symbol)
            if target == item.symbol:
                continue
            pos_side = PosSide.LONG if item.pos_side == "LONG" else PosSide.SHORT
            key = PositionKey(symbol=target, pos_side=pos_side)
            if key not in staged_ratios or key in reset_keys:
                needed_targets.add(target)
        marks: dict[str, Decimal] = {}
        for target in sorted(needed_targets):
            try:
                px = await self._live_mark_provider(target)
            except Exception as exc:  # noqa: BLE001
                log.warning("alias live mark fetch failed for %s: %s", target, exc)
                continue
            if px is not None and px.is_finite() and px > 0:
                marks[target] = px
        return marks

    def _alias_position(
        self,
        item: BridgePositionPayload,
        *,
        prefetched_marks: Mapping[str, Decimal],
        reset_keys: Collection[PositionKey],
        staged_ratios: dict[PositionKey, Decimal],
    ) -> BridgePositionPayload:
        target, fallback_divisor = self._resolve_alias(item.symbol)
        if target == item.symbol and fallback_divisor == Decimal("1"):
            return item
        pos_side = PosSide.LONG if item.pos_side == "LONG" else PosSide.SHORT
        key = PositionKey(symbol=target, pos_side=pos_side)
        if key in reset_keys:
            staged_ratios.pop(key, None)
        divisor = staged_ratios.get(key)
        if divisor is None:
            venue_mark = prefetched_marks.get(target)
            if venue_mark is not None and venue_mark > 0 and item.mark_price > 0:
                candidate = (item.mark_price / venue_mark).quantize(
                    _ALIAS_RATIO_QUANT, rounding=ROUND_HALF_UP
                )
                lo = fallback_divisor * _ALIAS_RATIO_MIN_FACTOR
                hi = fallback_divisor * _ALIAS_RATIO_MAX_FACTOR
                if lo <= candidate <= hi:
                    divisor = candidate
                    log.info(
                        "latched alias ratio %s->%s (%s): %s (leader=%s venue=%s)",
                        item.symbol,
                        target,
                        pos_side.value,
                        divisor,
                        item.mark_price,
                        venue_mark,
                    )
                else:
                    log.warning(
                        "alias live ratio %s->%s=%s outside sanity band [%s, %s]; "
                        "latching fallback %s for episode",
                        item.symbol,
                        target,
                        candidate,
                        lo,
                        hi,
                        fallback_divisor,
                    )
                    divisor = fallback_divisor
            else:
                log.info(
                    "latched fallback alias ratio %s->%s (%s): %s",
                    item.symbol,
                    target,
                    pos_side.value,
                    fallback_divisor,
                )
                divisor = fallback_divisor
            staged_ratios[key] = divisor
        scale_px = lambda v: (v / divisor) if v is not None else None  # noqa: E731
        return item.model_copy(
            update={
                "symbol": target,
                "qty": item.qty * divisor,
                "entry_price": item.entry_price / divisor,
                "mark_price": item.mark_price / divisor,
                "tp_price": scale_px(item.tp_price),
                "sl_price": scale_px(item.sl_price),
                "est_liq_price": scale_px(item.est_liq_price),
            }
        )

    def _alias_events(self, events: list[BridgeEventPayload]) -> list[BridgeEventPayload]:
        if not self._symbol_aliases or not events:
            return events
        out: list[BridgeEventPayload] = []
        for ev in events:
            target, _ = self._resolve_alias(ev.symbol)
            out.append(ev.model_copy(update={"symbol": target}) if target != ev.symbol else ev)
        return out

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

    def _hb_ahead_expired(self, now_mono: float) -> bool:
        if self._pending_hb_ahead is None:
            return False
        _, _, first_seen = self._pending_hb_ahead
        return (now_mono - first_seen) > self._heartbeat_lag_grace_seconds

    def is_contact_stale(self, now_mono: float | None = None) -> bool:
        """True when no valid bridge message arrived within ``stale_seconds`` or resync needed."""
        if self._resync_required or self._last_contact_monotonic is None:
            return True
        now = self._clock() if now_mono is None else now_mono
        if self._hb_ahead_expired(now):
            return True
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
        if self._hb_ahead_expired(now):
            return False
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

            # Same-epoch duplicate/out-of-order: idempotent no-op. Never roll
            # state backward on seq < self._last_seq, never accept a stale
            # old-epoch frame once a heartbeat announced a newer publisher epoch,
            # and allow exact-seq (payload.seq == self._last_seq) only when
            # count_mismatch explicitly requested a same-seq resync.
            stale_old_epoch = payload.epoch in self._retired_epochs or (
                self._resync_required
                and self._resync_expected_epoch is not None
                and self._epoch is not None
                and payload.epoch == self._epoch
                and payload.epoch != self._resync_expected_epoch
            )
            same_epoch = self._epoch is not None and payload.epoch == self._epoch
            same_seq_resync = (
                same_epoch
                and self._resync_required
                and self._resync_allow_same_seq
                and payload.seq == self._last_seq
                and (self._resync_expected_seq is None or payload.seq >= self._resync_expected_seq)
            )
            exact_current_duplicate = (
                not stale_old_epoch
                and same_epoch
                and payload.seq == self._last_seq
                and not same_seq_resync
            )
            stale_old_seq = same_epoch and payload.seq < self._last_seq
            if stale_old_epoch or stale_old_seq or exact_current_duplicate:
                if (
                    exact_current_duplicate
                    and not self._resync_required
                    and self._pending_hb_ahead is None
                ):
                    self._last_contact_monotonic = now_mono
                    if self._has_initial_state:
                        self.state.event_time = now_ms
                recovered = exact_current_duplicate and (not was_fresh) and self.is_fresh(now_mono)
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
                await self._ensure_alias_ratios_loaded()
                new_epoch = self._epoch is None or payload.epoch != self._epoch
                next_generation = self._generation + 1 if new_epoch else self._generation

                prev_state = self.state
                prev_positions = prev_state.positions
                prev_equity = prev_state.equity_usdt

                if payload.assets_value_usdt is not None and payload.assets_value_usdt > 0:
                    next_equity: Decimal | None = payload.assets_value_usdt
                else:
                    next_equity = prev_equity

                close_missing_episodes = False
                explicit_close_keys: set[PositionKey] = set()
                next_scrolled_closed: set[PositionKey] = set()
                staged_ratios = dict(self._episode_alias_ratios)

                if not payload.stream_is_live and was_initial:
                    # Overnight offline: preserve active positions, scrolled-close keys,
                    # and latched alias ratios unchanged.
                    aliased_events: list[BridgeEventPayload] = []
                    next_positions = {k: v for k, v in prev_positions.items() if v.qty != 0}
                    next_is_scrolled = prev_state.is_scrolled
                    next_visible_keys = prev_state.visible_keys
                    next_scrolled_closed = set(self._scrolled_closed_keys)
                    reset_keys: set[PositionKey] = set()
                else:
                    aliased_events = self._alias_events(payload.events)
                    closed_event_keys = _reset_keys_from_events(aliased_events)
                    effective_reset_keys = closed_event_keys if payload.stream_is_live else set()
                    prefetched_marks = await self._fetch_alias_marks_locked(
                        payload.positions,
                        reset_keys=effective_reset_keys,
                        staged_ratios=staged_ratios,
                    )
                    incoming: dict[PositionKey, PositionState] = {}
                    for raw_item in payload.positions:
                        item = self._alias_position(
                            raw_item,
                            prefetched_marks=prefetched_marks,
                            reset_keys=effective_reset_keys,
                            staged_ratios=staged_ratios,
                        )
                        key, pos = _to_position_state(item)
                        incoming[key] = pos

                    reset_keys = effective_reset_keys & set(incoming)

                    if not payload.stream_is_live:
                        # Initial offline frame after boot: freeze unseen follower legs as
                        # scrolled so an empty offline boot never closes open follower positions.
                        next_positions = dict(incoming)
                        next_is_scrolled = True
                        next_visible_keys = frozenset(incoming.keys())
                        next_scrolled_closed = set()
                        reset_keys = set()
                    elif payload.is_scrolled:
                        # Scrolled viewport: freeze previously active unseen positions, upsert
                        # incoming visible positions, and retain explicit closed/reversed keys
                        # across subsequent scrolled frames until unscrolled or reopened.
                        base_scrolled_closed = set() if new_epoch else self._scrolled_closed_keys
                        explicit_close_keys = closed_event_keys - set(incoming)
                        next_scrolled_closed = (
                            base_scrolled_closed - set(incoming)
                        ) | explicit_close_keys
                        next_positions = {
                            k: v
                            for k, v in prev_positions.items()
                            if v.qty != 0 and k not in next_scrolled_closed
                        }
                        next_positions.update(incoming)
                        next_is_scrolled = True
                        next_visible_keys = frozenset(incoming.keys()) | frozenset(
                            next_scrolled_closed
                        )
                    else:
                        # Unscrolled live frame: incoming positions is complete authoritative truth.
                        next_positions = dict(incoming)
                        next_is_scrolled = False
                        next_visible_keys = None
                        next_scrolled_closed = set()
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
                if payload.stream_is_live:
                    open_rows = await self._trades.all_open()
                    next_state.open_episode_keys = frozenset(
                        PositionKey(str(row["symbol"]), PosSide(str(row["pos_side"])))
                        for row in open_rows
                    )
                elif was_initial:
                    next_state.open_episode_keys = prev_state.open_episode_keys
                else:
                    next_state.open_episode_keys = None

                if close_missing_episodes:
                    next_ratios = {
                        k: v
                        for k, v in staged_ratios.items()
                        if k in next_positions and next_positions[k].qty != 0
                    }
                else:
                    # Offline or scrolled frames freeze unseen open episodes: keep their
                    # latched alias ratios intact unless explicitly closed on this frame.
                    next_ratios = {
                        k: v for k, v in staged_ratios.items() if k not in explicit_close_keys
                    }
                if next_ratios != self._episode_alias_ratios:
                    await self._persist_alias_ratios(next_ratios)

                next_active_count = sum(1 for pos in next_positions.values() if pos.qty != 0)
                still_needs_resync = False
                allow_same_seq_retry = self._resync_allow_same_seq
                if self._resync_required:
                    # A brand-new unseen epoch that is NOT the epoch we were waiting for
                    # (e.g. double restart ep-1 -> hb(ep-2) -> ms(ep-3), or crash/restart
                    # during a same-epoch seq resync) supersedes the abandoned resync state.
                    superseded_resync = (
                        self._epoch is not None
                        and payload.epoch != self._epoch
                        and payload.epoch != self._resync_expected_epoch
                    )
                    if not superseded_resync:
                        epoch_satisfied = (
                            self._resync_expected_epoch is None
                            or payload.epoch == self._resync_expected_epoch
                        )
                        seq_satisfied = (
                            self._resync_expected_seq is None
                            or payload.seq >= self._resync_expected_seq
                        )
                        if self._resync_expected_active is None or (
                            self._resync_expected_seq is not None
                            and payload.seq > self._resync_expected_seq
                        ):
                            active_satisfied = True
                        elif next_is_scrolled:
                            # Under is_scrolled=True, PentagonStream's heartbeat reports total
                            # tracked positions while master-state carries only visible cards
                            # plus retained prior off-screen legs, so local <= expected is valid.
                            active_satisfied = next_active_count <= self._resync_expected_active
                        else:
                            active_satisfied = next_active_count == self._resync_expected_active
                        still_needs_resync = not (
                            epoch_satisfied and seq_satisfied and active_satisfied
                        )
                        if (
                            still_needs_resync
                            and epoch_satisfied
                            and seq_satisfied
                            and not active_satisfied
                        ):
                            allow_same_seq_retry = True

                # Commit watermark, contact, and projected state atomically ONLY after
                # durable episode sync and ratio persistence succeed.
                if self._epoch is not None and payload.epoch != self._epoch:
                    self._retire_epoch(self._epoch)
                if (
                    self._resync_expected_epoch is not None
                    and payload.epoch != self._resync_expected_epoch
                ):
                    self._retire_epoch(self._resync_expected_epoch)
                self._epoch = payload.epoch
                self._last_seq = payload.seq
                self._generation = next_generation
                self._last_contact_monotonic = now_mono
                self._stream_is_live = payload.stream_is_live
                self._resync_required = still_needs_resync
                if not still_needs_resync:
                    self._resync_expected_epoch = None
                    self._resync_expected_seq = None
                    self._resync_allow_same_seq = False
                    self._resync_expected_active = None
                else:
                    self._resync_allow_same_seq = allow_same_seq_retry
                self._pending_hb_ahead = None
                self._scrolled_closed_keys = next_scrolled_closed
                self._episode_alias_ratios = next_ratios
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
                        events=aliased_events if payload.stream_is_live else [],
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

            stale_same_epoch = (
                self._epoch is not None
                and payload.epoch == self._epoch
                and payload.seq < self._last_seq
            )
            stale_pending_resync = (
                self._resync_required
                and self._resync_expected_seq is not None
                and (
                    (
                        self._resync_expected_epoch is not None
                        and payload.epoch == self._resync_expected_epoch
                    )
                    or (
                        self._resync_expected_epoch is None
                        and self._epoch is not None
                        and payload.epoch == self._epoch
                    )
                )
                and payload.seq < self._resync_expected_seq
            )
            stale_pending_ahead = (
                self._pending_hb_ahead is not None
                and payload.epoch == self._pending_hb_ahead[0]
                and payload.seq < self._pending_hb_ahead[1]
            )
            if (
                payload.epoch in self._retired_epochs
                or stale_same_epoch
                or stale_pending_resync
                or stale_pending_ahead
            ):
                return BridgeHeartbeatResult(
                    epoch=payload.epoch,
                    seq=payload.seq,
                    bridge_stale=not self.is_fresh(now_mono),
                    last_seq=self._last_seq,
                    active_positions=self.active_position_count(),
                    stream_is_live=self._stream_is_live,
                    recovered_from_stale=False,
                )

            epoch_mismatch = self._epoch is not None and payload.epoch != self._epoch
            local_active = self.active_position_count()
            count_mismatch = self._has_initial_state and (
                local_active > payload.active_positions
                if self.state.is_scrolled
                else local_active != payload.active_positions
            )
            seq_ahead = (
                self._epoch is not None
                and payload.epoch == self._epoch
                and payload.seq > self._last_seq
            )
            # Tolerate a single-tick in-flight race (hb.seq == _last_seq + 1 on the same
            # epoch) within a short grace window so routine 1-2ms heartbeat-ahead-of-state
            # ordering does not flap READY/degraded or spam Telegram.
            single_tick_in_flight = (
                not epoch_mismatch
                and not self._resync_required
                and self._has_initial_state
                and self._epoch is not None
                and payload.epoch == self._epoch
                and payload.seq == self._last_seq + 1
            )
            if single_tick_in_flight:
                if (
                    self._pending_hb_ahead is None
                    or self._pending_hb_ahead[0] != payload.epoch
                    or self._pending_hb_ahead[1] != payload.seq
                ):
                    self._pending_hb_ahead = (payload.epoch, payload.seq, now_mono)
                if not self._hb_ahead_expired(now_mono):
                    self._stream_is_live = payload.stream_is_live
                    self.state.stream_is_live = payload.stream_is_live
                    return BridgeHeartbeatResult(
                        epoch=payload.epoch,
                        seq=payload.seq,
                        bridge_stale=self.is_contact_stale(now_mono),
                        last_seq=self._last_seq,
                        active_positions=self.active_position_count(),
                        stream_is_live=self._stream_is_live,
                        recovered_from_stale=False,
                    )

            if epoch_mismatch or count_mismatch or seq_ahead:
                self._resync_required = True
                if epoch_mismatch:
                    same_expected = self._resync_expected_epoch == payload.epoch
                    if self._epoch is not None and self._epoch != payload.epoch:
                        self._retire_epoch(self._epoch)
                    if (
                        self._resync_expected_epoch is not None
                        and self._resync_expected_epoch != payload.epoch
                    ):
                        self._retire_epoch(self._resync_expected_epoch)
                    self._resync_expected_epoch = payload.epoch
                    if payload.seq > 0:
                        prev_exp = self._resync_expected_seq if same_expected else None
                        self._resync_expected_seq = max(prev_exp or 0, payload.seq)
                        if prev_exp is None or payload.seq >= prev_exp:
                            self._resync_expected_active = payload.active_positions
                    elif not same_expected:
                        self._resync_expected_seq = None
                        self._resync_expected_active = None
                    self._resync_allow_same_seq = False
                else:
                    prev_expected = self._resync_expected_seq
                    next_expected = max(prev_expected or 0, payload.seq)
                    self._resync_expected_seq = next_expected
                    if count_mismatch and not seq_ahead and payload.seq == self._last_seq:
                        self._resync_allow_same_seq = True
                    elif seq_ahead:
                        self._resync_allow_same_seq = False
                    if prev_expected is None or payload.seq >= prev_expected:
                        self._resync_expected_active = payload.active_positions
                self._pending_hb_ahead = None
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

            if self._pending_hb_ahead is None:
                self._last_contact_monotonic = now_mono
                if self._has_initial_state:
                    self.state.event_time = now_ms
            self._stream_is_live = payload.stream_is_live
            if self._has_initial_state:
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
