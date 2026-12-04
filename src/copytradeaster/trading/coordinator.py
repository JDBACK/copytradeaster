"""Coordinator: master deltas -> per-follower target states -> plans -> executor.

Fan-out is concurrent and isolated: one follower's error never blocks the rest;
3 consecutive follower errors raise the app-level degraded flag.

State-based reconciliation contract:
- Snapshot reads live in ``trading/snapshot_reader.py``;
- External close latch / own-protective provenance live in ``trading/external_close.py``;
- Desired target sizing & risk guards live in ``trading/target_builder.py``;
- Plan context binding, ref persistence & post-fill safety live in ``trading/post_execution.py``.
"""

from __future__ import annotations

import asyncio
import hashlib
import inspect
import json
import time
from collections import deque
from collections.abc import Awaitable, Callable, Collection, Mapping
from contextvars import ContextVar
from dataclasses import dataclass
from datetime import UTC, datetime
from decimal import Decimal
from typing import Any

from copytradeaster.aster.trading_api import AsterClient
from copytradeaster.domain.models import (
    AccountState,
    ActionKind,
    ExecutionAction,
    ExecutionPlan,
    PositionKey,
    PositionState,
    PosSide,
    RiskPolicy,
    SkipReason,
    TargetPosition,
    TargetState,
    ZeroReason,
    format_money,
)
from copytradeaster.logging_utils import error_category, get_logger, safe_fragment
from copytradeaster.master.projector import MasterDelta, MasterState
from copytradeaster.notifications.formatter import format_skip_reason
from copytradeaster.notifications.models import NotificationEvent, NotificationSeverity
from copytradeaster.notifications.protocol import (
    NotificationCallback,
    Notifier,
    as_notifier,
)
from copytradeaster.notifications.trade_cards import format_reentry_prompt
from copytradeaster.storage.repositories import (
    CopyTradeRepo,
    OrderLinkRepo,
    ReentryPromptRepo,
    SettingsRepo,
    SyncBasisRepo,
)
from copytradeaster.trading.executor import Executor
from copytradeaster.trading.external_close import (
    ExternalCloseCause,
    close_covers_qty,
    ended_by_own_protective,
    external_close_block_reason,
    observe_external_follower_closes,
    own_protective_filled,
)
from copytradeaster.trading.leverage import LeverageManager
from copytradeaster.trading.planner import build_plan, quantize_price_to_tick
from copytradeaster.trading.post_execution import (
    action_actual_drifted,
    bind_plan_context,
    canonical_target,
    persist_refs,
    post_execution_converge,
    targets_at_actual_qty,
)
from copytradeaster.trading.registry import FollowerRegistry
from copytradeaster.trading.snapshot_reader import (
    SCOPED_OPEN_ORDERS_LIMIT,
    STOP_TYPES,
    TP_TYPES,
    as_protective,
    bot_owned,
    pick_with_extras,
    read_follower_snapshot,
)
from copytradeaster.trading.target_builder import (
    LIQUIDATION_MMR_CUSHION,
    SkipRecord,
    TargetBuildContext,
    apply_operator_cap,
    build_targets,
    effective_stop,
    entry_leverage_for_stop,
    filters_for,
    is_short_leg,
    liquidation_violated,
    resolve_deposit_share,
    stop_usable,
    target_stop_for_existing,
)

log = get_logger(__name__)

POSTFILL_RECOMPUTE_DEBOUNCE_S = 2.0
POSTFILL_STATE_MAX_AGE_S = 10.0
DELTA_FANOUT_CONCURRENCY = 12
NOTIFICATION_KEY_CACHE_MAX = 4096

# Backward-compatible private aliases.
_safe_fragment = safe_fragment
_error_category = error_category
_canonical_target = canonical_target
_filters_for = filters_for
_bot_owned = bot_owned
_as_protective = as_protective
_pick_with_extras = pick_with_extras


@dataclass(slots=True)
class FollowerRuntime:
    account_id: str
    client: AsterClient
    identity: object
    lock: asyncio.Lock = None  # type: ignore[assignment]
    execution_mode: str = "REAL"

    def __post_init__(self) -> None:
        if self.lock is None:
            self.lock = asyncio.Lock()


class Coordinator:
    def __init__(
        self,
        followers: list[FollowerRuntime] | FollowerRegistry,
        settings: SettingsRepo,
        executor: Executor,
        trades: CopyTradeRepo,
        links: OrderLinkRepo,
        filters_provider: Callable[[], dict[str, object]],
        app_flags: SettingsRepo,
        symbol_whitelist: list[str],
        fee_buffer_pct: Decimal,
        working_type: str,
        on_notify: Callable[[str], Awaitable[None]] | None = None,
        stale_master_ms: int = 5000,
        notifier: Notifier | NotificationCallback | None = None,
        basis: SyncBasisRepo | None = None,
        snapshot_symbols: set[str] | None = None,
        leverage: LeverageManager | None = None,
        entry_admission: Callable[[], bool] | None = None,
        operator_max_leverage: int | None = None,
        liquidation_buffer_pct: Decimal | str | int = Decimal("0.005"),
        max_total_risk_pct: Decimal | None = None,
        snapshot_observer: Callable[[AccountState], None] | None = None,
        sizing_mode: str = "stop_risk",
        allow_naked_positions: bool = False,
        allow_dynamic_symbols: bool = False,
        deposit_share_margin_cap: Decimal = Decimal("0.95"),
        margin_sync_min_delta_usdt: Decimal = Decimal("1.0"),
        reentry_prompt_enabled: bool = False,
        reentry_prompt_ttl_s: int = ReentryPromptRepo.DEFAULT_TTL_SECONDS,
        reentry_prompts: ReentryPromptRepo | None = None,
        auto_reentry_on_stop_out: bool = False,
        auto_reentry_max_attempts_per_episode: int = 3,
        auto_reentry_cooldown_s: int = 30,
    ) -> None:
        self._registry = (
            followers if isinstance(followers, FollowerRegistry) else FollowerRegistry(followers)
        )
        self._settings = settings
        self._executor = executor
        self._trades = trades
        self._links = links
        self._filters_provider = filters_provider
        self._app_flags = app_flags
        self._whitelist = set(symbol_whitelist)
        self._sizing_mode = str(sizing_mode).strip().lower()
        if self._sizing_mode not in {"stop_risk", "deposit_share"}:
            raise ValueError("sizing_mode must be stop_risk or deposit_share")
        self._allow_naked_positions = bool(allow_naked_positions)
        self._allow_dynamic_symbols = bool(allow_dynamic_symbols) or ("*" in self._whitelist)
        self._deposit_share_margin_cap = deposit_share_margin_cap
        self._margin_sync_min_delta_usdt = margin_sync_min_delta_usdt
        self._fee_buffer = fee_buffer_pct
        self._working_type = working_type
        self._on_notify = on_notify
        self._notifier = as_notifier(notifier) if notifier is not None else None
        self._on_notify_accepts_event = self._callback_accepts_event(on_notify)
        self._stale_master_ms = stale_master_ms
        self._error_streaks: dict[str, int] = {}
        self._error_incidents: dict[str, int] = {}
        self._basis = basis
        if reentry_prompt_ttl_s <= 0:
            raise ValueError("reentry_prompt_ttl_s must be positive")
        self._reentry_prompt_enabled = bool(reentry_prompt_enabled)
        self._reentry_prompt_ttl_s = int(reentry_prompt_ttl_s)
        if auto_reentry_max_attempts_per_episode < 0:
            raise ValueError("auto_reentry_max_attempts_per_episode must be non-negative")
        if auto_reentry_cooldown_s < 0:
            raise ValueError("auto_reentry_cooldown_s must be non-negative")
        self._auto_reentry_on_stop_out = bool(auto_reentry_on_stop_out)
        self._auto_reentry_max_attempts_per_episode = int(auto_reentry_max_attempts_per_episode)
        self._auto_reentry_cooldown_s = int(auto_reentry_cooldown_s)
        if reentry_prompts is not None:
            self._reentry_prompts: ReentryPromptRepo | None = reentry_prompts
        elif basis is not None and getattr(basis, "db", None) is not None:
            self._reentry_prompts = ReentryPromptRepo(basis.db)
        else:
            self._reentry_prompts = None
        self._snapshot_symbols = snapshot_symbols
        self._snapshot_scope: ContextVar = ContextVar("snapshot_scope", default=snapshot_symbols)
        self._last_master_state: MasterState | None = None
        self._last_master_state_at: float = 0.0
        self._max_total_risk_pct = max_total_risk_pct
        self._snapshot_observer = snapshot_observer
        self._last_postfill_recompute: dict[str, float] = {}
        self._postfill_tasks: set[asyncio.Task] = set()
        self._postfill_admission_lock = asyncio.Lock()
        self._postfill_admission_open = True
        self._generation_admission_lock = asyncio.Lock()
        self._generation_idle = asyncio.Event()
        self._generation_idle.set()
        self._generation_admission_open = True
        self._active_generations = 0
        self._notification_keys_seen: set[str] = set()
        self._entry_skipped_hook: Callable[[str, str, str, str, str], Awaitable[None]] | None = None
        self._leverage = leverage
        if operator_max_leverage is not None and operator_max_leverage <= 0:
            raise ValueError("operator_max_leverage must be positive")
        self._operator_max_leverage = operator_max_leverage
        buffer = (
            liquidation_buffer_pct
            if isinstance(liquidation_buffer_pct, Decimal)
            else Decimal(str(liquidation_buffer_pct))
        )
        if not Decimal(0) <= buffer < Decimal(1):
            raise ValueError("liquidation_buffer_pct must be in [0, 1)")
        self._liquidation_buffer_pct = buffer
        self._entry_admission = entry_admission or (lambda: True)
        self._notification_key_order: deque[str] = deque()
        self._unsafe_entry_latches: dict[
            tuple[str, PositionKey], tuple[int | None, Decimal | None, ZeroReason]
        ] = {}

    def set_entry_skipped_hook(
        self,
        hook: Callable[[str, str, str, str, str], Awaitable[None]] | None,
    ) -> None:
        """Wire the durable ENTRY_SKIPPED feed writer (composition root only)."""
        self._entry_skipped_hook = hook

    @staticmethod
    def _callback_accepts_event(callback: Callable[..., Awaitable[None]] | None) -> bool:
        if callback is None or hasattr(callback, "emit"):
            return callback is not None
        try:
            parameters = list(inspect.signature(callback).parameters.values())
        except (TypeError, ValueError):
            return False
        if any(parameter.kind == inspect.Parameter.VAR_POSITIONAL for parameter in parameters):
            return True
        positional = [
            parameter
            for parameter in parameters
            if parameter.kind
            in (inspect.Parameter.POSITIONAL_ONLY, inspect.Parameter.POSITIONAL_OR_KEYWORD)
        ]
        if not positional:
            return False
        parameter = positional[0]
        annotation = parameter.annotation
        return (
            parameter.name in {"event", "notification", "notification_event"}
            or annotation is NotificationEvent
            or str(annotation).endswith("NotificationEvent")
        )

    def _delta_snapshot_scope(self, delta: MasterDelta) -> set[str] | None:
        """Compute scoped openOrders symbols for a WS delta hot path."""
        symbols: set[str] = set()
        for item in getattr(delta, "changed_symbols", ()) or ():
            raw = item.symbol if isinstance(item, PositionKey) else str(item or "")
            normalized = raw.strip().upper()
            if normalized == "*":
                if not self._snapshot_symbols:
                    return None
                base = {s for s in self._snapshot_symbols if s != "*"}
                if self._allow_dynamic_symbols:
                    base |= {
                        str(k.symbol).strip().upper()
                        for k in getattr(delta.state, "positions", {})
                        if str(k.symbol).strip()
                    }
                return base or None
            if normalized:
                symbols.add(normalized)
        if symbols:
            return symbols
        if not self._snapshot_symbols:
            return None
        return {s for s in self._snapshot_symbols if s != "*"} or None

    async def on_master_delta(self, delta: MasterDelta) -> None:
        self._last_master_state = delta.state
        self._last_master_state_at = time.monotonic()
        if not await self._enter_generation():
            return
        followers = self._registry.snapshot()
        semaphore = asyncio.Semaphore(DELTA_FANOUT_CONCURRENCY)
        token = self._snapshot_scope.set(self._delta_snapshot_scope(delta))
        try:
            master_fresh = self._state_fresh(delta.state)
            shared_trade_cache: dict[PositionKey, int | None] = {}

            async def _bounded_recompute(fr: FollowerRuntime) -> int:
                async with semaphore:
                    return await self._recompute_follower(
                        fr,
                        delta,
                        master_fresh=master_fresh,
                        active_trade_cache=shared_trade_cache,
                    )

            results = await asyncio.gather(
                *(_bounded_recompute(fr) for fr in followers),
                return_exceptions=True,
            )
            for fr, result in zip(followers, results, strict=True):
                if isinstance(result, Exception):
                    await self._handle_recompute_failure(fr, result)
                else:
                    self._error_streaks[fr.account_id] = 0
        finally:
            self._snapshot_scope.reset(token)
            await self._leave_generation()

    async def _handle_recompute_failure(self, fr: FollowerRuntime, exc: Exception) -> None:
        streak = self._error_streaks.get(fr.account_id, 0) + 1
        self._error_streaks[fr.account_id] = streak
        category = error_category(exc)
        log.error("follower %s recompute failed (%d): %s", fr.account_id, streak, category)
        if streak >= 3:
            await self._app_flags.set_flag("degraded", f"{fr.account_id}:recompute:{category}")
        if streak not in (1, 3):
            return
        safe_account = safe_fragment(fr.account_id)
        if streak == 1:
            incident = self._error_incidents.get(fr.account_id, 0) + 1
            self._error_incidents[fr.account_id] = incident
        else:
            incident = self._error_incidents.get(fr.account_id, 1)
        await self._notify(
            (
                f"Сверка follower {safe_account} не выполнена "
                f"(категория: {category}, инцидент {incident}, streak {streak})."
            ),
            event_key=(
                f"degraded:recompute:{safe_account}:incident-{incident}:streak-{streak}:{category}"
            ),
            account_id=fr.account_id,
            kind="follower.recompute_failed",
            severity=NotificationSeverity.WARN,
        )

    async def on_command_confirmed(self, account_id: str, action: ExecutionAction) -> None:
        """Post-fill safety net: re-run the affected follower asynchronously after fills."""
        if action.kind not in (ActionKind.MARKET_OPEN, ActionKind.MARKET_CLOSE):
            return
        now = time.monotonic()
        last = self._last_postfill_recompute.get(account_id, 0.0)
        if now - last < POSTFILL_RECOMPUTE_DEBOUNCE_S:
            return
        self._last_postfill_recompute[account_id] = now
        fr = self._registry.get(account_id)
        state = self._last_master_state
        captured_at = self._last_master_state_at
        if fr is None or state is None:
            return
        if time.monotonic() - captured_at > POSTFILL_STATE_MAX_AGE_S:
            log.info(
                "post-fill recompute skipped for %s: cached master state is stale",
                safe_fragment(account_id),
            )
            return
        async with self._postfill_admission_lock:
            if not self._postfill_admission_open:
                return
            task = asyncio.create_task(self._postfill_recompute(fr, state, symbol=action.symbol))
            self._postfill_tasks.add(task)
            task.add_done_callback(self._postfill_tasks.discard)

    async def _postfill_recompute(
        self, fr: FollowerRuntime, state: MasterState, *, symbol: str | None = None
    ) -> None:
        normalized = str(symbol or "").strip().upper()
        scope = (
            {normalized}
            if normalized
            else (set(self._snapshot_symbols) if self._snapshot_symbols else None)
        )
        token = self._snapshot_scope.set(scope)
        try:
            await self._executor.wait_until_idle(fr.account_id)
            await self._recompute_follower(
                fr,
                MasterDelta(frozenset({normalized} if normalized else {"*"}), state),
                use_latest_master=True,
            )
        except Exception as exc:  # noqa: BLE001 - notification path must not raise
            log.warning(
                "post-fill recompute failed for %s: %s",
                safe_fragment(fr.account_id),
                error_category(exc),
            )
        finally:
            self._snapshot_scope.reset(token)

    # --- admission barriers -----------------------------------------------------

    def _ensure_generation_state(self) -> asyncio.Lock:
        lock = getattr(self, "_generation_admission_lock", None)
        if lock is None:
            lock = asyncio.Lock()
            self._generation_admission_lock = lock
            self._generation_idle = asyncio.Event()
            self._generation_idle.set()
            self._generation_admission_open = True
            self._active_generations = 0
        return lock

    async def close_postfill_admission(self) -> None:
        lock = getattr(self, "_postfill_admission_lock", None)
        if lock is None:
            lock = asyncio.Lock()
            self._postfill_admission_lock = lock
        async with lock:
            self._postfill_admission_open = False

    async def open_postfill_admission(self) -> None:
        lock = getattr(self, "_postfill_admission_lock", None)
        if lock is None:
            lock = asyncio.Lock()
            self._postfill_admission_lock = lock
        async with lock:
            self._postfill_admission_open = True

    async def close_generation_admission(self, timeout_s: float = 5.0) -> None:
        if timeout_s <= 0:
            raise ValueError("timeout_s must be positive")
        lock = self._ensure_generation_state()
        async with lock:
            self._generation_admission_open = False
            if self._active_generations == 0:
                self._generation_idle.set()
            idle = self._generation_idle
        await asyncio.wait_for(idle.wait(), timeout=timeout_s)

    async def open_generation_admission(self) -> None:
        lock = self._ensure_generation_state()
        async with lock:
            self._generation_admission_open = True

    async def pause_barrier(self, timeout_s: float = 5.0) -> None:
        await self._app_flags.set_flag("allow_new_entries", "false")
        await self.close_generation_admission(timeout_s=timeout_s)

    async def resume_after_pause(self) -> None:
        await self._app_flags.set_flag("allow_new_entries", "true")
        await self.open_generation_admission()

    async def _enter_generation(self) -> bool:
        lock = self._ensure_generation_state()
        async with lock:
            if not self._generation_admission_open:
                return False
            self._active_generations += 1
            self._generation_idle.clear()
            return True

    async def _leave_generation(self) -> None:
        lock = getattr(self, "_generation_admission_lock", None)
        if lock is None:
            return
        async with lock:
            self._active_generations -= 1
            if self._active_generations <= 0:
                self._active_generations = 0
                self._generation_idle.set()

    # --- follower recompute -----------------------------------------------------

    def _state_fresh(self, master: MasterState) -> bool:
        if master.event_time <= 0:
            return True
        return (time.time() * 1000 - master.event_time) <= self._stale_master_ms

    async def _entries_allowed(self, policy: RiskPolicy) -> bool:
        if not policy.allow_new_entries:
            return False
        try:
            if not self._entry_admission():
                return False
        except Exception:
            return False
        get_flags = getattr(self._app_flags, "get_flags", None)
        if callable(get_flags):
            flags = await get_flags(("allow_new_entries", "emergency_active"))
            flag = flags.get("allow_new_entries")
            emergency = flags.get("emergency_active")
        else:
            flag = await self._app_flags.get_flag("allow_new_entries")
            emergency = await self._app_flags.get_flag("emergency_active")
        return flag != "false" and emergency != "true"

    async def _recompute_follower(
        self,
        fr: FollowerRuntime,
        delta: MasterDelta,
        *,
        master_fresh: bool | None = None,
        use_latest_master: bool = False,
        active_trade_cache: dict[PositionKey, int | None] | None = None,
    ) -> int:
        async with fr.lock, self._executor.mutation_context(fr.account_id):
            await self._executor.resolve_in_flight(fr.account_id, client=fr.client)
            if use_latest_master:
                latest = self._last_master_state
                latest_at = self._last_master_state_at
                if latest is None:
                    return 0
                if time.monotonic() - latest_at > POSTFILL_STATE_MAX_AGE_S:
                    log.info(
                        "post-fill recompute skipped for %s: cached master state aged out",
                        safe_fragment(fr.account_id),
                    )
                    return 0
                delta = MasterDelta(frozenset({"*"}), latest)
                master_fresh = None
                active_trade_cache = None
            return await self._recompute_follower_locked(
                fr,
                delta,
                master_fresh=master_fresh,
                active_trade_cache=active_trade_cache,
            )

    async def _recompute_follower_locked(
        self,
        fr: FollowerRuntime,
        delta: MasterDelta,
        *,
        master_fresh: bool | None = None,
        active_trade_cache: dict[PositionKey, int | None] | None = None,
    ) -> int:
        policy = await self._settings.get_policy(fr.account_id)
        if policy is None or not policy.enabled:
            return -1
        actual = await self._snapshot(fr)
        sync_external = getattr(getattr(self._basis, "db", None), "sync_external_writes", None)
        if callable(sync_external):
            await sync_external()
        trade_cache: dict[PositionKey, int | None] = (
            active_trade_cache if active_trade_cache is not None else {}
        )
        await self._observe_external_follower_closes(
            fr, delta.state, actual, active_trade_cache=trade_cache
        )
        effective_master_fresh = (
            self._state_fresh(delta.state) if master_fresh is None else master_fresh
        )
        targets, skips = await self._targets_for(
            fr.account_id,
            delta.state,
            actual,
            policy,
            client=fr.client,
            master_fresh=effective_master_fresh,
            active_trade_cache=trade_cache,
        )
        if self._auto_reentry_on_stop_out and effective_master_fresh:
            cleared_any = await self._maybe_auto_reentry_on_stop_out(
                fr.account_id,
                delta.state,
                actual,
                policy,
                skips,
                client=fr.client,
                active_trade_cache=trade_cache,
            )
            if cleared_any:
                targets, skips = await self._targets_for(
                    fr.account_id,
                    delta.state,
                    actual,
                    policy,
                    client=fr.client,
                    master_fresh=effective_master_fresh,
                    active_trade_cache=trade_cache,
                )
        await self._emit_skips(fr.account_id, skips, delta.state)
        if self._reentry_prompt_enabled:
            await self._maybe_emit_reentry_prompts(
                fr.account_id,
                delta.state,
                actual,
                policy,
                skips,
                client=fr.client,
                active_trade_cache=trade_cache,
            )

        plan = build_plan(
            actual,
            TargetState(account_id=fr.account_id, targets=targets),
            self._filters_provider(),  # type: ignore[arg-type]
            self._coid_factory(),
            working_type=self._working_type,
            margin_sync_min_delta_usdt=self._margin_sync_min_delta_usdt,
        )
        if not plan.actions:
            await self._persist_refs(fr.account_id, targets, failed=False, master=delta.state)
            return 0
        log.info(
            "[%s] plan: %s",
            fr.account_id,
            [
                (
                    a.kind.value,
                    a.payload.get("quantity")
                    or a.payload.get("leverage")
                    or a.payload.get("amount"),
                )
                for a in plan.actions
            ],
        )
        plan = await self._bind_plan_context(
            fr.account_id, targets, plan, actual, active_trade_cache=trade_cache
        )
        plan_results = await self._executor.submit(plan, client=fr.client)
        results = list(plan_results)
        safety_flattened: dict[PositionKey, ZeroReason] = {}
        converge_snapshot_box: list[AccountState | None] = [None]
        if any(
            action.kind in (ActionKind.MARKET_OPEN, ActionKind.MARKET_CLOSE)
            and result.status == "CONFIRMED"
            for action, result in zip(plan.actions, plan_results, strict=True)
        ):
            action_symbols = {
                str(action.symbol).strip().upper()
                for action in plan.actions
                if str(action.symbol or "").strip()
            }
            current_scope = self._snapshot_scope.get()
            converge_scope = (
                (set(current_scope) | action_symbols) if current_scope else (action_symbols or None)
            )
            token = self._snapshot_scope.set(converge_scope)
            try:
                safety_results = await self._post_execution_converge(
                    fr,
                    delta.state,
                    targets,
                    plan,
                    plan_results,
                    active_trade_cache=trade_cache,
                    flattened_reasons=safety_flattened,
                    last_snapshot_out=converge_snapshot_box,
                )
            finally:
                self._snapshot_scope.reset(token)
            results.extend(safety_results)
        await self._notify_command_results(fr.account_id, results)

        failed_ref_keys: set[PositionKey] = set(safety_flattened)
        for action, result in zip(plan.actions, plan_results, strict=True):
            if result.status == "CONFIRMED":
                continue
            if action.kind in (ActionKind.SET_MARGIN_TYPE, ActionKind.SET_LEVERAGE):
                failed_ref_keys.update(t.key for t in targets if t.key.symbol == action.symbol)
            elif action.kind in (ActionKind.MARKET_OPEN, ActionKind.MARKET_CLOSE):
                failed_ref_keys.add(
                    PositionKey(
                        action.symbol,
                        PosSide(action.payload.get("positionSide", action.position_side.value)),
                    )
                )

        # Persist converged refs BEFORE post-open isolated-margin parity sync so
        # scale-ins see the updated master_ref_abs and apply parity top-up immediately.
        await self._persist_refs(
            fr.account_id,
            targets,
            failed=bool(failed_ref_keys),
            failed_keys=failed_ref_keys,
            master=delta.state,
        )

        confirmed_open_keys = {
            PositionKey(
                action.symbol,
                PosSide(action.payload.get("positionSide", action.position_side.value)),
            )
            for action, result in zip(plan.actions, plan_results, strict=True)
            if action.kind == ActionKind.MARKET_OPEN and result.status == "CONFIRMED"
        } - set(safety_flattened)

        if self._sizing_mode == "deposit_share" and confirmed_open_keys:
            # Reuse post_execution_converge's final authoritative snapshot only
            # when no safety-flatten order mutated exchange state after it.
            post_converge_actual = converge_snapshot_box[0] if not safety_flattened else None
            margin_results = await self._sync_post_open_isolated_margin(
                fr,
                delta.state,
                policy,
                master_fresh=effective_master_fresh,
                active_trade_cache=trade_cache,
                actual=post_converge_actual,
            )
            results.extend(margin_results)
            # Only fetch a fresh snapshot for liquidation reporting when
            # ADJUST_MARGIN mutated exchange state (or no post-converge snapshot exists).
            verified_for_liq = (
                post_converge_actual
                if (not margin_results and post_converge_actual is not None)
                else None
            )
            await self._report_post_open_deposit_share_liquidation(
                fr,
                delta.state,
                confirmed_open_keys,
                active_trade_cache=trade_cache,
                verified=verified_for_liq,
            )

        if safety_flattened:
            await self._record_unsafe_entry_latches(
                fr.account_id,
                delta.state,
                safety_flattened,
                active_trade_cache=trade_cache,
            )

        return len(results)

    async def _report_post_open_deposit_share_liquidation(
        self,
        fr: FollowerRuntime,
        master: MasterState,
        opened_keys: set[PositionKey],
        *,
        active_trade_cache: dict[PositionKey, int | None] | None = None,
        verified: AccountState | None = None,
    ) -> None:
        """Report, never flatten, Deposit Share legs whose liquidation breaches the leader SL.

        The follower mirrors the leader 1:1 (same margin share), so the leader is exposed the same
        way. Flattening here dropped a leg the leader still held (2026-11-30 BTCUSDT, Testnet) and
        latched the episode as ``INSUFFICIENT_MARGIN``.
        """
        if not opened_keys:
            return
        if verified is None:
            verified = await self._snapshot(fr)
            await self._observe_external_follower_closes(
                fr, master, verified, active_trade_cache=active_trade_cache
            )
        filters_by_symbol = self._filters_provider()
        breaches: list[str] = []
        for key in sorted(opened_keys, key=lambda k: (k.symbol, k.pos_side.value)):
            pos = verified.positions.get(key)
            if pos is None or pos.qty == 0:
                continue
            mpos = master.positions.get(key)
            if mpos is None or mpos.qty == 0:
                continue
            master_stop = mpos.stop.stop_price if mpos.stop else None
            sym_filters = filters_by_symbol.get(key.symbol)
            if master_stop is not None and sym_filters is not None:
                master_stop = quantize_price_to_tick(
                    master_stop, sym_filters.tick_size, round_up=is_short_leg(mpos)
                )
            effective = (
                master_stop
                if self._stop_usable(mpos, master_stop)
                else (pos.stop.stop_price if pos.stop is not None else None)
            )
            if effective is not None and liquidation_violated(pos, effective, Decimal(0)):
                log.warning(
                    "[%s] %s:%s liquidation %s breaches leader stop %s; holding 1:1 (no flatten)",
                    fr.account_id,
                    key.symbol,
                    key.pos_side.value,
                    pos.liquidation_price,
                    effective,
                )
                breaches.append(f"{key.symbol}:{key.pos_side.value}")
        if not breaches:
            return
        reason = ",".join(breaches)
        safe_account = safe_fragment(fr.account_id)
        safe_reason = safe_fragment(reason)
        master_stamp = safe_fragment(master.event_time, "snapshot")
        await self._notify(
            f"Follower {safe_account}: ликвидация ближе стопа лидера ({safe_reason}); "
            "позиция оставлена 1:1, как у лидера.",
            event_key=f"liq-beyond-stop:{safe_account}:{master_stamp}:{safe_reason}",
            account_id=fr.account_id,
            kind="risk.liquidation_beyond_stop",
            severity=NotificationSeverity.WARN,
        )

    async def _record_unsafe_entry_latches(
        self,
        account_id: str,
        master: MasterState,
        flattened_reasons: Mapping[PositionKey, ZeroReason],
        *,
        active_trade_cache: dict[PositionKey, int | None] | None = None,
    ) -> None:
        filters_by_symbol = self._filters_provider()
        for key, zero_reason in flattened_reasons.items():
            if zero_reason not in {
                ZeroReason.SAFETY_UNPROTECTED_ENTRY,
                ZeroReason.LIQUIDATION_VIOLATION,
                ZeroReason.ISOLATED_MARGIN_SHORTFALL,
                ZeroReason.MARGIN_MODE_VIOLATION,
            }:
                continue
            trade_id: int | None = None
            if active_trade_cache is not None and key in active_trade_cache:
                trade_id = active_trade_cache[key]
            else:
                active = await self._trades.active_trade(key.symbol, key.pos_side.value)
                trade_id = int(active["trade_id"]) if active is not None else None
            mpos = master.positions.get(key)
            stop_level = (
                mpos.stop.stop_price if mpos is not None and mpos.stop is not None else None
            )
            sym_filters = filters_by_symbol.get(key.symbol)
            if stop_level is not None and sym_filters is not None and mpos is not None:
                stop_level = quantize_price_to_tick(
                    stop_level, sym_filters.tick_size, round_up=is_short_leg(mpos)
                )
            self._unsafe_entry_latches[(account_id, key)] = (trade_id, stop_level, zero_reason)

    async def _unsafe_entry_skip_reason(
        self,
        account_id: str,
        key: PositionKey,
        stop_level: Decimal | None,
        *,
        active_trade_cache: dict[PositionKey, int | None] | None = None,
    ) -> SkipReason | None:
        entry = self._unsafe_entry_latches.get((account_id, key))
        if entry is None:
            return None
        latched_trade_id, latched_stop, zero_reason = entry
        if active_trade_cache is not None and key in active_trade_cache:
            current_trade_id = active_trade_cache[key]
        else:
            active = await self._trades.active_trade(key.symbol, key.pos_side.value)
            current_trade_id = int(active["trade_id"]) if active is not None else None
        if current_trade_id != latched_trade_id or stop_level != latched_stop:
            self._unsafe_entry_latches.pop((account_id, key), None)
            return None
        if zero_reason in (ZeroReason.LIQUIDATION_VIOLATION, ZeroReason.ISOLATED_MARGIN_SHORTFALL):
            return SkipReason.INSUFFICIENT_MARGIN
        if zero_reason is ZeroReason.MARGIN_MODE_VIOLATION:
            return SkipReason.MARGIN_TYPE_MISMATCH
        return SkipReason.NO_STOP

    async def _sync_post_open_isolated_margin(
        self,
        fr: FollowerRuntime,
        master: MasterState,
        policy: RiskPolicy,
        *,
        master_fresh: bool | None = None,
        active_trade_cache: dict[PositionKey, int | None] | None = None,
        actual: AccountState | None = None,
    ) -> list:
        """Immediately apply isolated-margin parity top-ups after a MARKET_OPEN fill.

        In Deposit Share mode, joining a leader position that holds extra isolated
        collateral or existing unrealized profit requires topping up ``isolatedWallet``
        right after the market open so liquidation price matches the leader without
        waiting for the next periodic reconcile sweep.
        """
        if actual is None:
            actual = await self._snapshot(fr)
        post_targets, _ = await self._targets_for(
            fr.account_id,
            master,
            actual,
            policy,
            client=fr.client,
            master_fresh=master_fresh,
            active_trade_cache=active_trade_cache,
            margin_sync_only=True,
        )
        post_plan = build_plan(
            actual,
            TargetState(account_id=fr.account_id, targets=post_targets),
            self._filters_provider(),  # type: ignore[arg-type]
            self._coid_factory(),
            working_type=self._working_type,
            margin_sync_min_delta_usdt=self._margin_sync_min_delta_usdt,
        )
        margin_actions = [a for a in post_plan.actions if a.kind == ActionKind.ADJUST_MARGIN]
        if not margin_actions:
            return []
        margin_plan = ExecutionPlan(fr.account_id, master.event_time, margin_actions)
        margin_plan = await self._bind_plan_context(
            fr.account_id, post_targets, margin_plan, actual, active_trade_cache=active_trade_cache
        )
        log.info(
            "[%s] post-open isolated margin parity plan: %s",
            fr.account_id,
            [
                (a.symbol, a.position_side.value, a.payload.get("type"), a.payload.get("amount"))
                for a in margin_plan.actions
            ],
        )
        margin_results = await self._executor.submit(margin_plan, client=fr.client)
        await self._notify_command_results(fr.account_id, margin_results)
        return margin_results

    async def _emit_skips(
        self, account_id: str, skips: list[SkipRecord], master: MasterState
    ) -> None:
        safe_account = safe_fragment(account_id)
        for skip in skips:
            if skip.reason in {
                SkipReason.PAUSED,
                SkipReason.INTENTIONAL_FLAT,
                SkipReason.OWN_PROTECTIVE_FILLED,
            }:
                continue
            safe_symbol = safe_fragment(skip.symbol)
            safe_reason = safe_fragment(skip.reason.value)
            safe_pos_side = safe_fragment(skip.pos_side.value)
            episode = self._skip_episode_token(skip, master)
            skip_text = format_skip_reason(
                skip.symbol,
                skip.reason,
                skip.pos_side,
                account_id=account_id,
            )
            await self._notify(
                skip_text,
                event_key=(
                    f"skip:{safe_account}:{safe_symbol}:{safe_pos_side}:{safe_reason}:{episode}"
                ),
                account_id=account_id,
                kind="copy.skip",
                severity=NotificationSeverity.INFO,
            )
            hook = self._entry_skipped_hook
            if hook is not None:
                try:
                    await hook(
                        account_id,
                        skip.symbol,
                        skip.reason.value,
                        episode,
                        skip.pos_side.value,
                    )
                except Exception:
                    log.exception("entry skipped hook failed (account_id=%s)", account_id)

    async def _maybe_auto_reentry_on_stop_out(
        self,
        account_id: str,
        master: MasterState,
        actual: AccountState,
        policy: RiskPolicy,
        skips: list[SkipRecord],
        *,
        client: Any | None = None,
        active_trade_cache: dict[PositionKey, int | None] | None = None,
        now: datetime | None = None,
    ) -> bool:
        """Automatically clear the own-protective stop-out latch while the leader still holds.

        Strictly restricted to proven ``SL`` or ``LIQUIDATION`` closes (never manual closes or
        take-profit fills), gated on live master state, usable (unbreached) leader SL, per-episode
        attempt cap, and cooldown so cross-venue wicks cannot churn into an infinite loop.
        """
        if self._basis is None or self._auto_reentry_max_attempts_per_episode <= 0:
            return False
        if not master.stream_is_live:
            return False
        if not policy.enabled or not await self._entries_allowed(policy):
            return False
        now_dt = now if now is not None else datetime.now(UTC)
        mark_prices_fn = getattr(client, "mark_prices", None) if client is not None else None
        cleared_any = False
        for skip in skips:
            if skip.reason is not SkipReason.OWN_PROTECTIVE_FILLED:
                continue
            key = PositionKey(skip.symbol, skip.pos_side)
            master_pos = master.positions.get(key)
            if master_pos is None or master_pos.qty == 0:
                continue
            follower_pos = actual.positions.get(key)
            if follower_pos is not None and follower_pos.qty != 0:
                continue
            trade_id = skip.trade_id
            if trade_id is None:
                if active_trade_cache is not None and key in active_trade_cache:
                    trade_id = active_trade_cache[key]
                else:
                    active = await self._trades.active_trade(key.symbol, key.pos_side.value)
                    trade_id = int(active["trade_id"]) if active is not None else None
            if trade_id is None:
                continue
            obs = await self._basis.episode_observation(
                account_id,
                key.symbol,
                key.pos_side.value,
                trade_id,
            )
            if obs is None:
                continue
            if bool(obs["external_close_blocked"]) or not bool(obs["own_protective_filled"]):
                continue
            cause = str(obs["own_protective_cause"] or ExternalCloseCause.SL.value).upper()
            if cause not in {ExternalCloseCause.SL.value, ExternalCloseCause.LIQUIDATION.value}:
                continue
            generation = int(obs["reentry_generation"] or 0)
            if generation >= self._auto_reentry_max_attempts_per_episode:
                log.info(
                    "auto-reentry cap reached (%d/%d) account_id=%s symbol=%s side=%s trade_id=%s",
                    generation,
                    self._auto_reentry_max_attempts_per_episode,
                    safe_fragment(account_id),
                    safe_fragment(key.symbol),
                    key.pos_side.value,
                    trade_id,
                )
                continue
            if self._reentry_prompts is not None:
                latest_prompt = await self._reentry_prompts.latest_for_leg(
                    account_id, key.symbol, key.pos_side.value, trade_id
                )
                if (
                    latest_prompt is not None
                    and latest_prompt.status == "SKIPPED"
                    and latest_prompt.generation >= generation
                ):
                    log.info(
                        "auto-reentry suppressed (operator skipped generation=%d)"
                        " account_id=%s symbol=%s side=%s trade_id=%s",
                        generation,
                        safe_fragment(account_id),
                        safe_fragment(key.symbol),
                        key.pos_side.value,
                        trade_id,
                    )
                    continue
            if self._auto_reentry_cooldown_s > 0:
                raw_updated = obs["updated_at"]
                if raw_updated:
                    try:
                        latched_at = datetime.fromisoformat(str(raw_updated).replace("Z", "+00:00"))
                        if latched_at.tzinfo is None:
                            latched_at = latched_at.replace(tzinfo=UTC)
                        elapsed = (now_dt - latched_at.astimezone(UTC)).total_seconds()
                        if elapsed < self._auto_reentry_cooldown_s:
                            continue
                    except ValueError:
                        pass
            if master_pos.stop is None:
                if not self._allow_naked_positions:
                    log.info(
                        "auto-reentry deferred (missing leader SL; allow_naked_positions=false)"
                        " account_id=%s symbol=%s side=%s trade_id=%s",
                        safe_fragment(account_id),
                        safe_fragment(key.symbol),
                        key.pos_side.value,
                        trade_id,
                    )
                    continue
            else:
                venue_mark: Decimal | None = actual.symbol_mark_prices.get(key.symbol)
                if callable(mark_prices_fn):
                    try:
                        marks = await mark_prices_fn([key.symbol])
                        if isinstance(marks, dict):
                            raw_mark = marks.get(key.symbol)
                            if raw_mark is not None:
                                venue_mark = Decimal(str(raw_mark))
                    except Exception:  # noqa: BLE001 - fall back to snapshot/master mark_price
                        pass
                if not stop_usable(
                    master_pos, master_pos.stop.stop_price, venue_mark_price=venue_mark
                ):
                    log.info(
                        "auto-reentry deferred (breached leader SL) account_id=%s symbol=%s"
                        " side=%s trade_id=%s leader_sl=%s",
                        safe_fragment(account_id),
                        safe_fragment(key.symbol),
                        key.pos_side.value,
                        trade_id,
                        format_money(master_pos.stop.stop_price),
                    )
                    continue
            cleared = await self._basis.clear_episode_reentry_block(
                account_id,
                key.symbol,
                key.pos_side.value,
                trade_id,
            )
            if not cleared:
                continue
            cleared_any = True
            attempt = generation + 1
            safe_account = safe_fragment(account_id)
            safe_symbol = safe_fragment(key.symbol)
            safe_side = safe_fragment(key.pos_side.value)
            log.info(
                "auto-reentry triggered (%d/%d) account_id=%s symbol=%s side=%s"
                " trade_id=%s cause=%s",
                attempt,
                self._auto_reentry_max_attempts_per_episode,
                safe_account,
                safe_symbol,
                safe_side,
                trade_id,
                cause,
            )
            max_attempts = self._auto_reentry_max_attempts_per_episode
            await self._notify(
                (
                    f"Follower {safe_account}: авто-перезаход {safe_symbol} ({safe_side}) "
                    f"после {cause} (попытка {attempt}/{max_attempts}); "
                    "лидер всё ещё держит позицию."
                ),
                event_key=(
                    f"auto-reentry:{safe_account}:{safe_symbol}:{safe_side}:{trade_id}:g{attempt}"
                ),
                account_id=account_id,
                kind="risk.auto_reentry",
                severity=NotificationSeverity.INFO,
            )
        return cleared_any

    async def _maybe_emit_reentry_prompts(
        self,
        account_id: str,
        master: MasterState,
        actual: AccountState,
        policy: RiskPolicy,
        skips: list[SkipRecord],
        *,
        client: Any | None = None,
        active_trade_cache: dict[PositionKey, int | None] | None = None,
        now: datetime | None = None,
    ) -> None:
        """Emit Re-Entry Prompts on valid stop-outs and refresh expired prompts on new terms."""
        if self._basis is None or self._reentry_prompts is None:
            return
        if not master.stream_is_live:
            return
        if not policy.enabled or not await self._entries_allowed(policy):
            return
        now_dt = now if now is not None else datetime.now(UTC)
        mark_prices_fn = getattr(client, "mark_prices", None) if client is not None else None
        for skip in skips:
            if skip.reason is not SkipReason.OWN_PROTECTIVE_FILLED:
                continue
            key = PositionKey(skip.symbol, skip.pos_side)
            master_pos = master.positions.get(key)
            if master_pos is None or master_pos.qty == 0:
                continue
            follower_pos = actual.positions.get(key)
            if follower_pos is not None and follower_pos.qty != 0:
                continue
            trade_id = skip.trade_id
            if trade_id is None:
                if active_trade_cache is not None and key in active_trade_cache:
                    trade_id = active_trade_cache[key]
                else:
                    active = await self._trades.active_trade(key.symbol, key.pos_side.value)
                    trade_id = int(active["trade_id"]) if active is not None else None
            if trade_id is None:
                continue
            obs = await self._basis.episode_observation(
                account_id,
                key.symbol,
                key.pos_side.value,
                trade_id,
            )
            if obs is None:
                continue
            if bool(obs["external_close_blocked"]) or not bool(obs["own_protective_filled"]):
                continue

            # Never emit an automatic Re-Entry Prompt while the leader's SL is already breached.
            if master_pos.stop is None:
                if not self._allow_naked_positions:
                    log.info(
                        "reentry prompt deferred (missing leader SL; allow_naked_positions=false)"
                        " account_id=%s symbol=%s side=%s trade_id=%s",
                        safe_fragment(account_id),
                        safe_fragment(key.symbol),
                        key.pos_side.value,
                        trade_id,
                    )
                    continue
            else:
                venue_mark: Decimal | None = actual.symbol_mark_prices.get(key.symbol)
                if callable(mark_prices_fn):
                    try:
                        marks = await mark_prices_fn([key.symbol])
                        if isinstance(marks, dict):
                            raw_mark = marks.get(key.symbol)
                            if raw_mark is not None:
                                venue_mark = Decimal(str(raw_mark))
                    except Exception:  # noqa: BLE001 - fall back to snapshot/master mark_price
                        pass
                if not stop_usable(
                    master_pos, master_pos.stop.stop_price, venue_mark_price=venue_mark
                ):
                    log.info(
                        "reentry prompt deferred (breached leader SL) account_id=%s symbol=%s"
                        " side=%s trade_id=%s leader_sl=%s",
                        safe_fragment(account_id),
                        safe_fragment(key.symbol),
                        key.pos_side.value,
                        trade_id,
                        format_money(master_pos.stop.stop_price),
                    )
                    continue

            cause = str(obs["own_protective_cause"] or ExternalCloseCause.SL.value).upper()
            generation = int(obs["reentry_generation"] or 0)
            if (
                self._auto_reentry_on_stop_out
                and self._auto_reentry_max_attempts_per_episode > 0
                and cause in {ExternalCloseCause.SL.value, ExternalCloseCause.LIQUIDATION.value}
                and generation < self._auto_reentry_max_attempts_per_episode
            ):
                # Auto-reentry still has remaining attempts (e.g. waiting on cooldown);
                # suppress manual Re-Entry Prompt so we do not falsely report auto-reentry
                # disabled or race against the automatic re-entry path.
                continue
            leader_entry = (
                format_money(master_pos.entry_price) if master_pos.entry_price > 0 else None
            )
            leader_sl = (
                format_money(master_pos.stop.stop_price) if master_pos.stop is not None else None
            )
            leader_tp = (
                format_money(master_pos.take_profit.stop_price)
                if master_pos.take_profit is not None
                else None
            )
            share = resolve_deposit_share(master, master_pos)
            deposit_share_str = format_money(share) if share is not None else None

            latest = await self._reentry_prompts.latest_for_leg(
                account_id, key.symbol, key.pos_side.value, trade_id
            )
            if latest is None or generation > latest.generation:
                prompt, created = await self._reentry_prompts.create_if_absent(
                    account_id=account_id,
                    symbol=key.symbol,
                    pos_side=key.pos_side.value,
                    trade_id=trade_id,
                    generation=generation,
                    cause=cause,
                    ttl_seconds=self._reentry_prompt_ttl_s,
                    leader_entry=leader_entry,
                    leader_sl=leader_sl,
                    leader_tp=leader_tp,
                    deposit_share=deposit_share_str,
                    now=now_dt,
                )
            elif (
                latest.status == "EXPIRED"
                or (latest.status == "PENDING" and latest.expires_at <= now_dt)
            ) and (leader_sl != latest.leader_sl or leader_entry != latest.leader_entry):
                # Prior prompt expired (not explicitly SKIPPED) and leader changed SL or entry.
                prompt, created = await self._reentry_prompts.create_refresh_prompt(
                    account_id=account_id,
                    symbol=key.symbol,
                    pos_side=key.pos_side.value,
                    trade_id=trade_id,
                    min_generation=generation,
                    cause=cause,
                    ttl_seconds=self._reentry_prompt_ttl_s,
                    leader_entry=leader_entry,
                    leader_sl=leader_sl,
                    leader_tp=leader_tp,
                    deposit_share=deposit_share_str,
                    allow_after_skip=False,
                    reuse_pending_if_unchanged=True,
                    now=now_dt,
                )
            else:
                continue

            if not created:
                continue

            text = format_reentry_prompt(
                symbol=key.symbol,
                pos_side=key.pos_side.value,
                cause=cause,
                leader_entry=leader_entry,
                leader_sl=leader_sl,
                leader_tp=leader_tp,
                deposit_share=deposit_share_str,
            )
            safe_account = safe_fragment(account_id)
            safe_symbol = safe_fragment(key.symbol)
            safe_pos_side = safe_fragment(key.pos_side.value)
            prompt_gen = prompt.generation
            event_key = (
                f"reentry:{safe_account}:{safe_symbol}:{safe_pos_side}:{trade_id}:g{prompt_gen}"
            )
            metadata = {
                "account_id": account_id,
                "symbol": key.symbol,
                "pos_side": key.pos_side.value,
                "trade_id": trade_id,
                "generation": prompt.generation,
                "cause": cause,
                "leader_entry": leader_entry,
                "leader_sl": leader_sl,
                "leader_tp": leader_tp,
                "deposit_share": deposit_share_str,
                "token": prompt.token,
                "expires_at": prompt.expires_at.isoformat(),
            }
            await self._notify(
                text,
                event_key=event_key,
                account_id=account_id,
                kind="REENTRY_PROMPT",
                severity=NotificationSeverity.WARN,
                trade_ref=prompt.token,
                action="reentry_prompt",
                metadata=metadata,
            )

    @staticmethod
    def _skip_episode_token(skip: SkipRecord, master: MasterState) -> str:
        if skip.trade_id is not None:
            return f"trade-{skip.trade_id}"
        position = master.positions.get(PositionKey(skip.symbol, skip.pos_side))
        material = {
            "symbol": skip.symbol,
            "pos_side": skip.pos_side.value,
            "qty": None if position is None else str(position.qty),
            "entry": None if position is None else str(position.entry_price),
            "stop": (
                None if position is None or position.stop is None else str(position.stop.stop_price)
            ),
            "tp": (
                None
                if position is None or position.take_profit is None
                else str(position.take_profit.stop_price)
            ),
        }
        digest = hashlib.sha256(
            json.dumps(material, sort_keys=True, separators=(",", ":")).encode()
        ).hexdigest()[:16]
        return f"state-{digest}"

    async def _notify_command_results(self, account_id: str, results: list) -> None:
        safe_account = safe_fragment(account_id)
        for result in results:
            if result.status == "CONFIRMED":
                continue
            safe_status = safe_fragment(result.status)
            safe_reason = safe_fragment(result.error or result.status)
            await self._notify(
                (
                    f"Follower {safe_account}: команда не подтверждена "
                    f"({safe_status}, категория: {safe_reason})."
                ),
                event_key=(
                    f"degraded:command:{safe_account}:{safe_fragment(result.command_key)}:"
                    f"{safe_status}:{safe_reason}"
                ),
                account_id=account_id,
                kind="execution.degraded",
                severity=NotificationSeverity.WARN,
            )

    # --- delegated submodule facades (preserve test & internal seams) -----------

    async def _snapshot(
        self,
        fr: FollowerRuntime,
        *,
        snapshot_scope: Collection[str] | None = None,
        scoped_only: bool = False,
    ) -> AccountState:
        filters = self._filters_provider()
        known_symbols = set(filters.keys()) if filters else None
        effective_scope = (
            snapshot_scope
            if (snapshot_scope is not None or scoped_only)
            else self._snapshot_scope.get()
        )
        return await read_follower_snapshot(
            fr.account_id,
            fr.client,
            snapshot_scope=effective_scope,
            leverage=self._leverage,
            snapshot_observer=self._snapshot_observer,
            known_symbols=known_symbols,
            scoped_only=scoped_only,
        )

    async def _targets_for(
        self,
        account_id: str,
        master: MasterState,
        actual: AccountState,
        policy: RiskPolicy,
        *,
        client: AsterClient | None = None,
        master_fresh: bool | None = None,
        active_trade_cache: dict[PositionKey, int | None] | None = None,
        margin_sync_only: bool = False,
    ) -> tuple[list[TargetPosition], list[SkipRecord]]:
        if master_fresh is None:
            master_fresh = self._state_fresh(master)
        entries_allowed = await self._entries_allowed(policy)
        ctx = TargetBuildContext(
            account_id=account_id,
            master=master,
            actual=actual,
            policy=policy,
            client=client,
            master_fresh=master_fresh,
            entries_allowed=entries_allowed,
            whitelist=self._whitelist,
            filters_by_symbol=self._filters_provider(),
            fee_buffer=self._fee_buffer,
            leverage=self._leverage,
            operator_max_leverage=self._operator_max_leverage,
            liquidation_buffer_pct=self._liquidation_buffer_pct,
            max_total_risk_pct=self._max_total_risk_pct,
            basis=self._basis,
            skip_record=self._skip_record,
            external_close_block_reason=lambda aid, key: self._external_close_block_reason(
                aid, key, active_trade_cache=active_trade_cache
            ),
            own_protective_filled=lambda aid, key: self._own_protective_filled(
                aid, key, active_trade_cache=active_trade_cache
            ),
            ended_by_own_protective=lambda aid, key: self._ended_by_own_protective(
                aid, key, active_trade_cache=active_trade_cache
            ),
            prev_master_abs=self._prev_master_abs,
            sizing_mode=self._sizing_mode,
            allow_naked_positions=self._allow_naked_positions,
            allow_dynamic_symbols=self._allow_dynamic_symbols,
            deposit_share_margin_cap=self._deposit_share_margin_cap,
            margin_sync_min_delta_usdt=self._margin_sync_min_delta_usdt,
            unsafe_entry_skip_reason=lambda aid, key, stop: self._unsafe_entry_skip_reason(
                aid, key, stop, active_trade_cache=active_trade_cache
            ),
            margin_sync_only=margin_sync_only,
        )
        return await build_targets(ctx)

    async def _post_execution_converge(
        self,
        fr: FollowerRuntime,
        master: MasterState,
        targets: list[TargetPosition],
        executed_plan: ExecutionPlan,
        executed_results: list,
        *,
        active_trade_cache: dict[PositionKey, int | None] | None = None,
        flattened_reasons: dict[PositionKey, ZeroReason] | None = None,
        last_snapshot_out: list[AccountState | None] | None = None,
    ) -> list:
        async def _capture_snapshot() -> AccountState:
            snap = await self._snapshot(fr)
            if last_snapshot_out is not None:
                last_snapshot_out[0] = snap
            return snap

        return await post_execution_converge(
            account_id=fr.account_id,
            client=fr.client,
            master=master,
            targets=targets,
            executed_plan=executed_plan,
            executed_results=executed_results,
            snapshot_fn=_capture_snapshot,
            observe_closes_fn=lambda actual: self._observe_external_follower_closes(
                fr, master, actual, active_trade_cache=active_trade_cache
            ),
            bind_plan_fn=lambda tgts, plan, actual: self._bind_plan_context(
                fr.account_id, tgts, plan, actual, active_trade_cache=active_trade_cache
            ),
            filters_provider=self._filters_provider,
            coid_factory=self._coid_factory,
            executor=self._executor,
            app_flags=self._app_flags,
            notify_fn=self._notify,
            stop_usable_fn=self._stop_usable,
            liquidation_violated_fn=self._liquidation_violated,
            fee_buffer=self._fee_buffer,
            whitelist=self._whitelist,
            working_type=self._working_type,
            allow_naked_positions=self._allow_naked_positions,
            allow_dynamic_symbols=self._allow_dynamic_symbols,
            sizing_mode=self._sizing_mode,
            flattened_reasons=flattened_reasons,
        )

    @staticmethod
    def _targets_at_actual_qty(
        targets: list[TargetPosition], actual: AccountState
    ) -> list[TargetPosition]:
        return targets_at_actual_qty(targets, actual)

    async def _persist_refs(
        self,
        account_id: str,
        targets: list[TargetPosition],
        *,
        failed: bool = False,
        failed_keys: set[PositionKey] | None = None,
        master: MasterState,
    ) -> None:
        await persist_refs(
            account_id,
            targets,
            failed=failed,
            failed_keys=failed_keys,
            master=master,
            basis=self._basis,
        )

    async def _bind_plan_context(
        self,
        account_id: str,
        targets: list[TargetPosition],
        plan: ExecutionPlan,
        actual: AccountState,
        *,
        active_trade_cache: dict[PositionKey, int | None] | None = None,
    ) -> ExecutionPlan:
        return await bind_plan_context(
            account_id,
            targets,
            plan,
            actual,
            basis=self._basis,
            trades=self._trades,
            commands=self.commands,
            active_trade_cache=active_trade_cache,
        )

    @staticmethod
    def _action_actual_drifted(
        action: ExecutionAction, actual: AccountState, target: TargetPosition
    ) -> bool:
        return action_actual_drifted(action, actual, target)

    async def _skip_record(self, key: PositionKey, reason: SkipReason) -> SkipRecord:
        active = await self._trades.active_trade(key.symbol, key.pos_side.value)
        trade_id = int(active["trade_id"]) if active is not None else None
        return SkipRecord(
            symbol=key.symbol, reason=reason, pos_side=key.pos_side, trade_id=trade_id
        )

    def _apply_operator_cap(self, leverage: int | None) -> int | None:
        return apply_operator_cap(leverage, self._operator_max_leverage)

    def _liquidation_violated(self, follower_pos: PositionState, stop: Decimal) -> bool:
        return liquidation_violated(follower_pos, stop, self._liquidation_buffer_pct)

    def _entry_leverage_for_stop(
        self,
        expected_entry: Decimal,
        stop_price: Decimal,
        policy: RiskPolicy,
        leverage: int | None,
        margin_type: str | None = None,
    ) -> int | None:
        return entry_leverage_for_stop(
            expected_entry,
            stop_price,
            policy,
            leverage,
            liquidation_buffer_pct=self._liquidation_buffer_pct,
            operator_max_leverage=self._operator_max_leverage,
            fee_buffer=self._fee_buffer,
            margin_type=margin_type,
        )

    def _stop_usable(self, master_pos: PositionState, stop: Decimal | None) -> bool:
        return stop_usable(master_pos, stop)

    def _effective_stop(
        self, master_pos: PositionState, master_stop: Decimal | None, follower_pos: PositionState
    ) -> tuple[Decimal | None, str]:
        return effective_stop(master_pos, master_stop, follower_pos)

    def _target_stop_for_existing(
        self,
        master_pos: PositionState,
        master_stop: Decimal | None,
        master_stop_type: str,
        follower_pos: PositionState,
    ) -> tuple[Decimal | None, str]:
        return target_stop_for_existing(master_pos, master_stop, master_stop_type, follower_pos)

    async def _prev_master_abs(self, account_id: str, key: PositionKey) -> Decimal | None:
        if self._basis is None:
            return None
        row = await self._basis.get(account_id, key.symbol, key.pos_side.value)
        if row is None:
            return None
        value = Decimal(str(row["master_ref_abs"]))
        return value if value > 0 else None

    async def _observe_external_follower_closes(
        self,
        fr: FollowerRuntime,
        master: MasterState,
        actual: AccountState,
        *,
        active_trade_cache: dict[PositionKey, int | None] | None = None,
    ) -> None:
        await observe_external_follower_closes(
            fr.account_id,
            master,
            actual,
            whitelist=self._whitelist,
            basis=self._basis,
            trades=self._trades,
            commands=self.commands,
            links=self._links,
            client_lookup=self._client_for,
            active_trade_cache=active_trade_cache,
            allow_dynamic_symbols=self._allow_dynamic_symbols,
            filters_by_symbol=self._filters_provider(),
        )

    @staticmethod
    def _close_covers_qty(close_row, previous_qty: Decimal) -> bool:
        return close_covers_qty(close_row, previous_qty)

    async def _external_close_block_reason(
        self,
        account_id: str,
        key: PositionKey,
        *,
        active_trade_cache: dict[PositionKey, int | None] | None = None,
    ) -> str | None:
        return await external_close_block_reason(
            account_id,
            key,
            basis=self._basis,
            trades=self._trades,
            active_trade_cache=active_trade_cache,
        )

    async def _ended_by_own_protective(
        self,
        account_id: str,
        key: PositionKey,
        *,
        active_trade_cache: dict[PositionKey, int | None] | None = None,
    ) -> bool:
        return await ended_by_own_protective(
            account_id,
            key,
            basis=self._basis,
            trades=self._trades,
            links=self._links,
            client_lookup=self._client_for,
            active_trade_cache=active_trade_cache,
        )

    async def _own_protective_filled(
        self,
        account_id: str,
        key: PositionKey,
        *,
        active_trade_cache: dict[PositionKey, int | None] | None = None,
    ) -> bool:
        return await own_protective_filled(
            account_id,
            key,
            basis=self._basis,
            trades=self._trades,
            active_trade_cache=active_trade_cache,
        )

    def _client_for(self, account_id: str):
        for fr in self._registry.snapshot():
            if fr.account_id == account_id:
                return fr.client
        return None

    def _coid_factory(self):
        def factory(kind, symbol, seq):
            return f"ct-{symbol}-{kind.value.lower()[:8]}-{seq:04d}"

        return factory

    # --- notifications & lifecycle properties -----------------------------------

    async def _notify(
        self,
        text: str,
        *,
        event_key: str | None = None,
        account_id: str | None = None,
        kind: str = "engine.info",
        severity: NotificationSeverity = NotificationSeverity.INFO,
        trade_ref: str | None = None,
        action: str | None = None,
        metadata: Mapping[str, Any] | None = None,
    ) -> None:
        notification_key = event_key or f"{kind}:{safe_fragment(account_id)}"
        if notification_key in self._notification_keys_seen:
            return
        if self._notifier is not None:
            event = NotificationEvent(
                event_key=notification_key,
                account_id=account_id,
                kind=kind,
                severity=severity,
                text=text,
                trade_ref=trade_ref,
                action=action,
                metadata=metadata,
            )
            try:
                await self._notifier.emit(event)
            except Exception:  # noqa: BLE001 - sink failures are isolated
                log.exception(
                    "notification enqueue failed (event_key=%s kind=%s account_id=%s)",
                    event.event_key,
                    event.kind,
                    event.account_id,
                )
                return
            self._remember_notification_key(notification_key)
            return
        if self._on_notify is not None:
            try:
                if self._on_notify_accepts_event:
                    await self._on_notify(
                        NotificationEvent(
                            event_key=notification_key,
                            account_id=account_id,
                            kind=kind,
                            severity=severity,
                            text=text,
                            trade_ref=trade_ref,
                            action=action,
                            metadata=metadata,
                        )
                    )
                else:
                    await self._on_notify(text)
            except Exception:  # noqa: BLE001 - legacy sink is also best-effort
                log.exception("legacy notification callback failed")
                return
            self._remember_notification_key(notification_key)

    def _remember_notification_key(self, event_key: str) -> None:
        self._notification_keys_seen.add(event_key)
        self._notification_key_order.append(event_key)
        while len(self._notification_key_order) > NOTIFICATION_KEY_CACHE_MAX:
            expired = self._notification_key_order.popleft()
            self._notification_keys_seen.discard(expired)

    @property
    def followers(self) -> list[FollowerRuntime]:
        return list(self._registry.snapshot())

    @property
    def registry(self) -> FollowerRegistry:
        return self._registry

    async def drain_postfill_tasks(
        self, timeout_s: float = 5.0, *, close_admission: bool = True
    ) -> None:
        if timeout_s <= 0:
            raise ValueError("timeout_s must be positive")
        if close_admission:
            await self.close_postfill_admission()
        deadline = time.monotonic() + timeout_s
        while self._postfill_tasks:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                tasks = tuple(self._postfill_tasks)
                for task in tasks:
                    task.cancel()
                await asyncio.gather(*tasks, return_exceptions=True)
                return
            tasks = tuple(self._postfill_tasks)
            try:
                await asyncio.wait_for(
                    asyncio.gather(*tasks, return_exceptions=True), timeout=remaining
                )
            except TimeoutError:
                for task in tasks:
                    task.cancel()
                await asyncio.gather(*tasks, return_exceptions=True)
                return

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
        self._last_master_state = delta.state
        self._last_master_state_at = time.monotonic()
        effective_scope = snapshot_scope if snapshot_scope is not None else self._snapshot_symbols
        token = self._snapshot_scope.set(effective_scope)
        try:
            return await self._recompute_follower(fr, delta, master_fresh=master_fresh)
        finally:
            self._snapshot_scope.reset(token)
            await self._leave_generation()

    async def snapshot_follower(
        self,
        fr: FollowerRuntime,
        *,
        snapshot_scope: Collection[str] | None = None,
        scoped_only: bool = False,
    ) -> AccountState:
        async with fr.lock:
            return await self._snapshot(fr, snapshot_scope=snapshot_scope, scoped_only=scoped_only)

    async def snapshot_follower_locked(self, fr: FollowerRuntime) -> AccountState:
        return await self._snapshot(fr)

    async def targets_for(
        self,
        account_id: str,
        master: MasterState,
        actual: AccountState,
        policy: RiskPolicy,
        *,
        client: AsterClient | None = None,
    ) -> tuple[list[TargetPosition], list[SkipRecord]]:
        return await self._targets_for(account_id, master, actual, policy, client=client)


__all__ = [
    "Coordinator",
    "DELTA_FANOUT_CONCURRENCY",
    "FollowerRuntime",
    "LIQUIDATION_MMR_CUSHION",
    "NOTIFICATION_KEY_CACHE_MAX",
    "POSTFILL_RECOMPUTE_DEBOUNCE_S",
    "POSTFILL_STATE_MAX_AGE_S",
    "SCOPED_OPEN_ORDERS_LIMIT",
    "STOP_TYPES",
    "SkipRecord",
    "TP_TYPES",
]
