"""Authoritative Signal Bridge MasterState projector and freshness watchdog."""

from __future__ import annotations

import asyncio
import time
from collections.abc import Awaitable, Callable, Collection, Mapping
from decimal import Decimal

from copytradeaster.bridge import aliases as _al
from copytradeaster.bridge import heartbeat as _hb
from copytradeaster.bridge import projection as _pr
from copytradeaster.bridge.protocol import BridgeHeartbeatPayload, BridgeMasterStatePayload
from copytradeaster.domain.models import PositionKey, PositionState, PosSide
from copytradeaster.logging_utils import get_logger
from copytradeaster.master.projector import MasterDelta, MasterState
from copytradeaster.storage.repositories import CopyTradeRepo, SettingsRepo

log = get_logger(__name__)
_MAX_RETIRED_EPOCHS = 64

_ALIAS_RATIOS_FLAG_KEY = _al._ALIAS_RATIOS_FLAG_KEY
BridgeSymbolAlias = _al.BridgeSymbolAlias
parse_bridge_symbol_aliases = _al.parse_bridge_symbol_aliases
BridgeApplyResult = _pr.BridgeApplyResult
BridgeHeartbeatResult = _pr.BridgeHeartbeatResult
BridgeHealthStatus = _pr.BridgeHealthStatus
_to_position_state = _pr.to_position_state
_position_equal = _pr.position_equal
_diff_changed_symbols = _pr.diff_changed_symbols
_reset_keys_from_events = _pr.reset_keys_from_events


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
        trades_db = getattr(trades, "db", None)
        self._settings: SettingsRepo | None = (
            settings if settings is not None else (SettingsRepo(trades_db) if trades_db else None)
        )
        self._on_delta = on_delta
        self._stale_seconds = float(stale_seconds)
        self._heartbeat_lag_grace_seconds = float(heartbeat_lag_grace_seconds)
        self._on_state_change, self._on_contact = on_state_change, on_contact
        self._clock = clock
        self._wall_clock_ms = wall_clock_ms or (lambda: int(time.time() * 1000))
        self._symbol_aliases: dict[str, BridgeSymbolAlias] = {
            k.strip().upper(): v for k, v in (symbol_aliases or {}).items()
        }
        self._known_symbols_provider = known_symbols_provider
        self._live_mark_provider = live_mark_provider
        self._episode_alias_ratios: dict[PositionKey, Decimal] = {}
        self._alias_ratios_loaded = False

        self.state = MasterState()
        self._lock = asyncio.Lock()
        self._epoch: str | None = None
        self._last_seq = self._generation = 0
        self._has_initial_state = self._stream_is_live = False
        self._last_contact_monotonic: float | None = None
        self._resync_required = self._resync_allow_same_seq = False
        self._resync_expected_epoch: str | None = None
        self._resync_expected_seq: int | None = None
        self._resync_expected_active: int | None = None
        self._retired_epochs: dict[str, None] = {}
        self._pending_hb_ahead: tuple[str, int, float] | None = None
        self._scrolled_closed_keys: set[PositionKey] = set()

    def _retire_epoch(self, epoch: str | None) -> None:
        if not epoch or epoch in self._retired_epochs:
            return
        self._retired_epochs[epoch] = None
        while len(self._retired_epochs) > _MAX_RETIRED_EPOCHS:
            self._retired_epochs.pop(next(iter(self._retired_epochs)))

    async def _ensure_alias_ratios_loaded(self) -> None:
        if self._alias_ratios_loaded:
            return
        self._alias_ratios_loaded = True
        await _al.load_persisted_alias_ratios(
            self._settings, self._trades, self._symbol_aliases, self._episode_alias_ratios
        )

    async def _sync_episodes(
        self,
        positions: dict[PositionKey, PositionState],
        *,
        close_missing: bool,
        reset_keys: set[PositionKey],
        close_keys: set[PositionKey] | None = None,
    ) -> None:
        await _pr.sync_episodes(
            self._trades,
            positions,
            close_missing=close_missing,
            reset_keys=reset_keys,
            close_keys=close_keys,
        )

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
        return (
            self._pending_hb_ahead is not None
            and (now_mono - self._pending_hb_ahead[2]) > self._heartbeat_lag_grace_seconds
        )

    def is_contact_stale(self, now_mono: float | None = None) -> bool:
        if self._resync_required or self._last_contact_monotonic is None:
            return True
        now = self._clock() if now_mono is None else now_mono
        return (
            self._hb_ahead_expired(now)
            or (now - self._last_contact_monotonic) > self._stale_seconds
        )

    def is_fresh(self, now_mono: float | None = None) -> bool:
        if (
            self._resync_required
            or not self._has_initial_state
            or self._last_contact_monotonic is None
        ):
            return False
        now = self._clock() if now_mono is None else now_mono
        return (
            not self._hb_ahead_expired(now)
            and (now - self._last_contact_monotonic) <= self._stale_seconds
        )

    def health(self, now_mono: float | None = None) -> BridgeHealthStatus:
        return BridgeHealthStatus(
            self._has_initial_state,
            self.is_contact_stale(now_mono),
            self._epoch,
            self._last_seq,
            self._stream_is_live,
            self.active_position_count(),
        )

    async def apply_master_state(self, payload: BridgeMasterStatePayload) -> BridgeApplyResult:
        """Apply one validated ``master-state`` frame with epoch/seq dedup & episode sync."""
        pending_delta: MasterDelta | None = None
        notify_contact: tuple[bool, bool] | None = None

        async with self._lock:
            now_mono, now_ms = self._clock(), self._wall_clock_ms()
            was_fresh, was_initial = self.is_fresh(now_mono), self._has_initial_state
            is_dup, exact_dup = _hb.classify_state_duplicate(self, payload)
            if is_dup:
                if exact_dup and not self._resync_required and self._pending_hb_ahead is None:
                    self._last_contact_monotonic = now_mono
                    if self._has_initial_state:
                        self.state.event_time = now_ms
                recovered = exact_dup and (not was_fresh) and self.is_fresh(now_mono)
                if recovered:
                    notify_contact = (False, True)
                    pending_delta = MasterDelta(frozenset({"*"}), self.state.snapshot_copy())
                result = BridgeApplyResult(
                    "duplicate",
                    self._epoch or payload.epoch,
                    self._last_seq,
                    self.active_position_count(),
                    frozenset(),
                    False,
                    recovered,
                )
            else:
                result, notify_contact, pending_delta = await self._apply_fresh_master_state(
                    payload,
                    now_mono=now_mono,
                    now_ms=now_ms,
                    was_fresh=was_fresh,
                    was_initial=was_initial,
                )

        if notify_contact is not None and self._on_contact is not None:
            await self._on_contact(notify_contact[0], notify_contact[1])
        if pending_delta is not None:
            await self._on_delta(pending_delta)
        return result

    async def _apply_fresh_master_state(
        self,
        payload: BridgeMasterStatePayload,
        *,
        now_mono: float,
        now_ms: int,
        was_fresh: bool,
        was_initial: bool,
    ) -> tuple[BridgeApplyResult, tuple[bool, bool] | None, MasterDelta | None]:
        await self._ensure_alias_ratios_loaded()
        new_epoch = self._epoch is None or payload.epoch != self._epoch
        next_gen = self._generation + 1 if new_epoch else self._generation
        prev_state = self.state
        prev_positions, prev_equity = prev_state.positions, prev_state.equity_usdt
        next_equity = (
            payload.assets_value_usdt
            if payload.assets_value_usdt is not None and payload.assets_value_usdt > 0
            else prev_equity
        )
        staged_ratios = dict(self._episode_alias_ratios)
        (
            aliased_events,
            next_positions,
            next_is_scrolled,
            next_vis,
            next_scrolled_closed,
            explicit_close,
            reset_keys,
            close_missing,
        ) = await _pr.project_positions_and_events(
            payload=payload,
            was_initial=was_initial,
            new_epoch=new_epoch,
            prev_state=prev_state,
            prev_scrolled_closed=self._scrolled_closed_keys,
            staged_ratios=staged_ratios,
            symbol_aliases=self._symbol_aliases,
            known_symbols_provider=self._known_symbols_provider,
            live_mark_provider=self._live_mark_provider,
        )

        used = sum(
            (p.isolated_wallet or Decimal(0) for p in next_positions.values() if p.qty != 0),
            Decimal(0),
        )
        next_avail = (
            max(Decimal(0), next_equity - used)
            if next_equity is not None
            else prev_state.available_usdt
        )
        next_state = MasterState(
            available_usdt=next_avail,
            positions=next_positions,
            event_time=now_ms,
            generation=next_gen,
            equity_usdt=next_equity,
            is_scrolled=next_is_scrolled,
            visible_keys=next_vis,
            stream_is_live=payload.stream_is_live,
        )
        await self._sync_episodes(
            next_positions,
            close_missing=close_missing,
            reset_keys=reset_keys,
            close_keys=explicit_close,
        )
        if payload.stream_is_live:
            open_rows = await self._trades.all_open()
            next_state.open_episode_keys = frozenset(
                PositionKey(str(r["symbol"]), PosSide(str(r["pos_side"]))) for r in open_rows
            )
        elif was_initial:
            next_state.open_episode_keys = prev_state.open_episode_keys

        next_ratios = (
            {
                k: v
                for k, v in staged_ratios.items()
                if k in next_positions and next_positions[k].qty != 0
            }
            if close_missing
            else {k: v for k, v in staged_ratios.items() if k not in explicit_close}
        )
        if next_ratios != self._episode_alias_ratios:
            await _al.persist_alias_ratios(self._settings, self._symbol_aliases, next_ratios)

        next_active = sum(1 for p in next_positions.values() if p.qty != 0)
        still_resync, same_seq_retry = _pr.evaluate_resync_status(
            resync_required=self._resync_required,
            current_epoch=self._epoch,
            expected_epoch=self._resync_expected_epoch,
            expected_seq=self._resync_expected_seq,
            expected_active=self._resync_expected_active,
            allow_same_seq=self._resync_allow_same_seq,
            payload_epoch=payload.epoch,
            payload_seq=payload.seq,
            next_active_count=next_active,
            next_is_scrolled=next_is_scrolled,
        )
        _hb.commit_state_watermark(
            self,
            payload_epoch=payload.epoch,
            payload_seq=payload.seq,
            stream_is_live=payload.stream_is_live,
            next_gen=next_gen,
            now_mono=now_mono,
            still_resync=still_resync,
            same_seq_retry=same_seq_retry,
            next_scrolled_closed=next_scrolled_closed,
            next_ratios=next_ratios,
            next_state=next_state,
        )

        is_initial = not was_initial
        recovered = was_initial and (not was_fresh) and self.is_fresh(now_mono)
        changed = (
            frozenset({"*"})
            if (is_initial or recovered or new_epoch)
            else _pr.diff_changed_symbols(
                prev_positions,
                next_positions,
                prev_equity=prev_equity,
                next_equity=next_equity,
                events=aliased_events if payload.stream_is_live else [],
            )
        )
        notify = (is_initial, recovered) if (is_initial or recovered) else None
        delta = MasterDelta(changed, self.state.snapshot_copy()) if changed else None
        res = BridgeApplyResult(
            "applied",
            self._epoch,
            self._last_seq,
            self.active_position_count(),
            changed,
            is_initial,
            recovered,
        )
        return res, notify, delta

    async def apply_heartbeat(self, payload: BridgeHeartbeatPayload) -> BridgeHeartbeatResult:
        """Process one validated ``heartbeat`` frame and refresh bridge liveness."""
        async with self._lock:
            result, notify_contact, pending_delta = _hb.apply_heartbeat_locked(
                self, payload, now_mono=self._clock(), now_ms=self._wall_clock_ms()
            )
        if notify_contact is not None and self._on_contact is not None:
            await self._on_contact(notify_contact[0], notify_contact[1])
        if pending_delta is not None:
            await self._on_delta(pending_delta)
        return result


__all__ = [
    "BridgeApplyResult",
    "BridgeHealthStatus",
    "BridgeHeartbeatResult",
    "BridgeSymbolAlias",
    "SignalBridgeSource",
    "parse_bridge_symbol_aliases",
]
