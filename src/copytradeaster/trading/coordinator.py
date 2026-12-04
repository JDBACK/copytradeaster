"""Coordinator: master deltas to per-follower targets, execution plans, and isolated fan-out."""

from __future__ import annotations

import asyncio
import time
from collections import deque
from collections.abc import Awaitable, Callable
from contextvars import ContextVar
from dataclasses import dataclass, field
from decimal import Decimal
from typing import Any

from copytradeaster.aster.trading_api import AsterClient
from copytradeaster.domain import models as dm
from copytradeaster.logging_utils import get_logger
from copytradeaster.master.projector import MasterDelta, MasterState
from copytradeaster.notifications.protocol import NotificationCallback, Notifier, as_notifier
from copytradeaster.storage import repositories as sr
from copytradeaster.trading import coordinator_gates as _cg
from copytradeaster.trading import coordinator_notify as _cn
from copytradeaster.trading import post_execution as _pe
from copytradeaster.trading import snapshot_reader as _sr
from copytradeaster.trading import target_builder as _tb
from copytradeaster.trading.executor import Executor
from copytradeaster.trading.leverage import LeverageManager
from copytradeaster.trading.planner import build_plan
from copytradeaster.trading.registry import FollowerRegistry

log = get_logger(__name__)
POSTFILL_RECOMPUTE_DEBOUNCE_S, POSTFILL_STATE_MAX_AGE_S, DELTA_FANOUT_CONCURRENCY = 2.0, 10.0, 12
NOTIFICATION_KEY_CACHE_MAX = _cn.NOTIFICATION_KEY_CACHE_MAX
SCOPED_OPEN_ORDERS_LIMIT, STOP_TYPES, TP_TYPES = (
    _sr.SCOPED_OPEN_ORDERS_LIMIT,
    _sr.STOP_TYPES,
    _sr.TP_TYPES,
)
LIQUIDATION_MMR_CUSHION, SkipRecord = _tb.LIQUIDATION_MMR_CUSHION, _tb.SkipRecord
_FILL_KINDS = (dm.ActionKind.MARKET_OPEN, dm.ActionKind.MARKET_CLOSE)


@dataclass(slots=True)
class FollowerRuntime:
    account_id: str
    client: AsterClient
    identity: object
    lock: asyncio.Lock = field(default_factory=asyncio.Lock)
    execution_mode: str = "REAL"


class Coordinator(_cg.CoordinatorGatesMixin):
    """Fans out master deltas to followers under bounded concurrency and isolated locks."""

    def __init__(
        self,
        followers: list[FollowerRuntime] | FollowerRegistry,
        settings: sr.SettingsRepo,
        executor: Executor,
        trades: sr.CopyTradeRepo,
        links: sr.OrderLinkRepo,
        filters_provider: Callable[[], dict[str, Any]],
        app_flags: sr.SettingsRepo,
        symbol_whitelist: list[str],
        fee_buffer_pct: Decimal,
        working_type: str,
        on_notify: Callable[[str], Awaitable[None]] | None = None,
        stale_master_ms: int = 5000,
        notifier: Notifier | NotificationCallback | None = None,
        basis: sr.SyncBasisRepo | None = None,
        snapshot_symbols: set[str] | None = None,
        leverage: LeverageManager | None = None,
        entry_admission: Callable[[], bool] | None = None,
        operator_max_leverage: int | None = None,
        liquidation_buffer_pct: Decimal | str | int = Decimal("0.005"),
        max_total_risk_pct: Decimal | None = None,
        snapshot_observer: Callable[[dm.AccountState], None] | None = None,
    ) -> None:
        if operator_max_leverage is not None and operator_max_leverage <= 0:
            raise ValueError("operator_max_leverage must be positive")
        buf = Decimal(str(liquidation_buffer_pct))
        if not Decimal(0) <= buf < Decimal(1):
            raise ValueError("liquidation_buffer_pct must be in [0, 1)")
        s = self
        s._registry = (
            followers if isinstance(followers, FollowerRegistry) else FollowerRegistry(followers)
        )
        s._settings, s._executor, s._trades, s._links = settings, executor, trades, links
        s._filters_provider, s._app_flags = filters_provider, app_flags
        s._whitelist, s._fee_buffer, s._working_type = (
            set(symbol_whitelist),
            fee_buffer_pct,
            working_type,
        )
        s._on_notify = on_notify
        s._notifier = as_notifier(notifier) if notifier is not None else None
        s._on_notify_accepts_event = _cn.callback_accepts_event(on_notify)
        s._stale_master_ms, s._basis, s._snapshot_symbols = stale_master_ms, basis, snapshot_symbols
        s._snapshot_scope: ContextVar = ContextVar("snapshot_scope", default=snapshot_symbols)
        s._error_streaks, s._error_incidents = {}, {}
        s._last_master_state, s._last_master_state_at = None, 0.0
        s._max_total_risk_pct, s._snapshot_observer = max_total_risk_pct, snapshot_observer
        s._last_postfill_recompute, s._postfill_tasks = {}, set()
        s._postfill_admission_lock, s._postfill_admission_open = asyncio.Lock(), True
        s._gen_lock()
        s._notification_keys_seen, s._notification_key_order = set(), deque()
        s._entry_skipped_hook = None
        s._leverage, s._operator_max_leverage = leverage, operator_max_leverage
        s._liquidation_buffer_pct, s._entry_admission = buf, entry_admission or (lambda: True)

    _post_execution_converge = _pe.post_execution_converge
    _notify = _cn.emit_notification
    targets_for = _tb.build_targets_for_coordinator

    def set_entry_skipped_hook(self, hook: Callable[..., Awaitable[None]] | None) -> None:
        self._entry_skipped_hook = hook

    def _delta_snapshot_scope(self, delta: MasterDelta) -> set[str] | None:
        default = set(self._snapshot_symbols) if self._snapshot_symbols else None
        syms: set[str] = set()
        for item in getattr(delta, "changed_symbols", ()) or ():
            raw = item.symbol if isinstance(item, dm.PositionKey) else str(item or "")
            if (norm := raw.strip().upper()) == "*":
                return default
            if norm:
                syms.add(norm)
        return syms or default

    def _state_fresh(self, master: MasterState) -> bool:
        return (
            master.event_time <= 0
            or time.time() * 1000 - master.event_time <= self._stale_master_ms
        )

    async def _entries_allowed(self, policy: dm.RiskPolicy) -> bool:
        if not policy.allow_new_entries:
            return False
        try:
            if not self._entry_admission():
                return False
        except Exception:
            return False
        if callable(get_flags := getattr(self._app_flags, "get_flags", None)):
            f = await get_flags(("allow_new_entries", "emergency_active"))
            return f.get("allow_new_entries") != "false" and f.get("emergency_active") != "true"
        a = await self._app_flags.get_flag("allow_new_entries") != "false"
        return a and await self._app_flags.get_flag("emergency_active") != "true"

    async def on_master_delta(self, delta: MasterDelta) -> None:
        self._last_master_state, self._last_master_state_at = delta.state, time.monotonic()
        if not await self._enter_generation():
            return
        followers, sem = self._registry.snapshot(), asyncio.Semaphore(DELTA_FANOUT_CONCURRENCY)
        token = self._snapshot_scope.set(self._delta_snapshot_scope(delta))
        try:
            fresh, cache = self._state_fresh(delta.state), {}

            async def _run(fr: FollowerRuntime) -> int:
                async with sem:
                    return await self._recompute_follower(
                        fr, delta, master_fresh=fresh, active_trade_cache=cache
                    )

            outcomes = await asyncio.gather(*(_run(f) for f in followers), return_exceptions=True)
            for fr, res in zip(followers, outcomes, strict=True):
                if isinstance(res, Exception):
                    await _cn.handle_recompute_failure(self, fr, res)
                else:
                    self._error_streaks[fr.account_id] = 0
        finally:
            self._snapshot_scope.reset(token)
            await self._leave_generation()

    async def on_command_confirmed(self, account_id: str, action: dm.ExecutionAction) -> None:
        await self._schedule_postfill(
            account_id, action, POSTFILL_RECOMPUTE_DEBOUNCE_S, POSTFILL_STATE_MAX_AGE_S
        )

    async def _recompute_follower(
        self,
        fr: FollowerRuntime,
        delta: MasterDelta,
        *,
        master_fresh: bool | None = None,
        use_latest_master: bool = False,
        active_trade_cache: dict[dm.PositionKey, int | None] | None = None,
    ) -> int:
        async with fr.lock, self._executor.mutation_context(fr.account_id):
            await self._executor.resolve_in_flight(fr.account_id, client=fr.client)
            if use_latest_master:
                latest, age = self._last_master_state, time.monotonic() - self._last_master_state_at
                if latest is None or age > POSTFILL_STATE_MAX_AGE_S:
                    return 0
                delta = MasterDelta(frozenset({"*"}), latest)
                master_fresh = active_trade_cache = None
            return await self._recompute_follower_locked(
                fr, delta, master_fresh=master_fresh, active_trade_cache=active_trade_cache
            )

    async def _recompute_follower_locked(
        self,
        fr: FollowerRuntime,
        delta: MasterDelta,
        *,
        master_fresh: bool | None = None,
        active_trade_cache: dict[dm.PositionKey, int | None] | None = None,
    ) -> int:
        policy = await self._settings.get_policy(fr.account_id)
        if policy is None or not policy.enabled:
            return -1
        actual, aid = await self._snapshot(fr), fr.account_id
        db = getattr(self._basis, "db", None)
        if callable(sync := getattr(db, "sync_external_writes", None)):
            await sync()
        cache = {} if active_trade_cache is None else active_trade_cache
        await _pe.observe_closes(self, aid, delta.state, actual, cache)
        tkw = dict(client=fr.client, master_fresh=master_fresh, active_trade_cache=cache)
        targets, skips = await self.targets_for(aid, delta.state, actual, policy, **tkw)
        await _cn.emit_skips(self, aid, skips, delta.state)
        ts, flt = dm.TargetState(aid, targets), self._filters_provider()
        plan = build_plan(actual, ts, flt, self._coid_factory(), working_type=self._working_type)
        results: list = []
        if plan.actions:
            plan = await _pe.bind_plan(self, aid, targets, plan, actual, cache)
            results = await self._executor.submit(plan, client=fr.client)
            if any(
                a.kind in _FILL_KINDS and r.status == "CONFIRMED"
                for a, r in zip(plan.actions, results, strict=True)
            ):
                syms = {s for a in plan.actions if (s := str(a.symbol or "").strip().upper())}
                cur = self._snapshot_scope.get()
                tok = self._snapshot_scope.set((set(cur) | syms) if cur else (syms or None))
                try:
                    more = await self._post_execution_converge(
                        fr, delta.state, targets, plan, results, active_trade_cache=cache
                    )
                    results.extend(more)
                finally:
                    self._snapshot_scope.reset(tok)
            await _cn.notify_command_results(self, aid, results)
        failed = any(r.status != "CONFIRMED" for r in results)
        await _pe.persist_refs(aid, targets, failed=failed, master=delta.state, basis=self._basis)
        return len(results)

    async def _snapshot(self, fr: FollowerRuntime) -> dm.AccountState:
        scope, lev, obs = self._snapshot_scope.get(), self._leverage, self._snapshot_observer
        return await _sr.read_follower_snapshot(
            fr.account_id, fr.client, snapshot_scope=scope, leverage=lev, snapshot_observer=obs
        )

    async def _skip_record(self, key: dm.PositionKey, reason: dm.SkipReason) -> SkipRecord:
        active = await self._trades.active_trade(key.symbol, key.pos_side.value)
        tid = int(active["trade_id"]) if active else None
        return SkipRecord(key.symbol, reason, key.pos_side, tid)

    def _liquidation_violated(self, follower_pos: dm.PositionState, stop: Decimal) -> bool:
        return _tb.liquidation_violated(follower_pos, stop, self._liquidation_buffer_pct)

    def _client_for(self, account_id: str):
        return next(
            (f.client for f in self._registry.snapshot() if f.account_id == account_id), None
        )

    def _coid_factory(self):
        return lambda kind, sym, seq: f"ct-{sym}-{kind.value.lower()[:8]}-{seq:04d}"

    @property
    def followers(self) -> list[FollowerRuntime]:
        return list(self._registry.snapshot())

    @property
    def registry(self) -> FollowerRegistry:
        return self._registry

    @property
    def commands(self):
        return self._executor._commands

    async def recompute_follower(
        self,
        fr: FollowerRuntime,
        delta: MasterDelta,
        *,
        snapshot_scope: set[str] | None = None,
        master_fresh: bool | None = None,
    ) -> int:
        if not await self._enter_generation():
            return -1
        self._last_master_state, self._last_master_state_at = delta.state, time.monotonic()
        sc = self._snapshot_symbols if snapshot_scope is None else snapshot_scope
        tok = self._snapshot_scope.set(sc)
        try:
            return await self._recompute_follower(fr, delta, master_fresh=master_fresh)
        finally:
            self._snapshot_scope.reset(tok)
            await self._leave_generation()

    async def snapshot_follower(self, fr: FollowerRuntime) -> dm.AccountState:
        async with fr.lock:
            return await self._snapshot(fr)

    async def snapshot_follower_locked(self, fr: FollowerRuntime) -> dm.AccountState:
        return await self._snapshot(fr)
