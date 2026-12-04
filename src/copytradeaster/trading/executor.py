"""Durable executor: submits ExecutionPlans through the persistent journal.

Per plan (docs/ARCHITECTURE.md §7):
- command_key = sha256(account|trade_id|kind|canonical payload)[:24] - long-term
  service idempotency;
- client_order_id = "ct" + command_key (+ "r{attempt}" on retries), fits
  ^[\\.A-Z\\:/a-z0-9_-]{1,36}$;
- statuses: PENDING -> SENDING -> SUBMITTED -> CONFIRMED / UNKNOWN / FAILED;
- 503/timeout/-1000/-1006/-1007 => UNKNOWN, resolved via ``trading/recovery.py``
  before any retry;
- per-account lock serializes mutations (nonce ordering, ARCHITECTURE §8).
"""

from __future__ import annotations

import asyncio
import dataclasses
import hashlib
import inspect
import json
from collections.abc import Awaitable, Callable
from contextlib import asynccontextmanager
from dataclasses import dataclass
from decimal import Decimal
from typing import Any, NamedTuple

from copytradeaster.aster.trading_api import AsterClient, AsterError, PlaceOrderRequest
from copytradeaster.domain.models import (
    ActionKind,
    ExecutionAction,
    ExecutionPlan,
    PosSide,
    Side,
    row_isolated_collateral,
)
from copytradeaster.logging_utils import get_logger
from copytradeaster.storage.repositories import CommandRepo, OrderLinkRepo, SettingsRepo
from copytradeaster.trading.builder_attribution import (
    AttributionDecision,
    AttributionKind,
    BuilderAttribution,
    is_builder_attribution_rejection,
)
from copytradeaster.trading.recovery import (
    BOOT_QUERY_ATTEMPTS,
    BOOT_QUERY_BACKOFF_S,
    MARKET_KINDS,
    NO_FILL_TERMINAL_STATUSES,
    RECOVERY_QUERY_ATTEMPTS,
    RECOVERY_QUERY_BACKOFF_S,
    UNKNOWN_CODES,
    UNKNOWN_HTTP,
    BootResolutionReport,
    MarketRecoveryContext,
    OrderObserver,
    OrderResolution,
    ResolutionOutcome,
    close_fill_proof,
    is_unknown_error,
    observe_order,
    read_position_amount,
    resolution_from_order,
    resolve_adjust_margin_boot,
    resolve_cancel_boot,
    resolve_set_leverage_boot,
    resolve_set_margin_type_boot,
    safe_error_category,
)
from copytradeaster.trading.recovery import (
    resolve_boot_unknowns as _resolve_boot_unknowns_impl,
)
from copytradeaster.trading.recovery import (
    resolve_exchange_outcome as _resolve_exchange_outcome_impl,
)

log = get_logger(__name__)

PERCENT_PRICE_CODE = -4131
PERCENT_PRICE_CLOSE_RETRY_DELAY_S = 0.5
MAX_ATTEMPTS = 3
RUNTIME_RESOLUTION_INTERVAL_S = 1.0

# Stage 3 Part 2 corrective: only these kinds may DIRECT-retry after an
# authoritative Builder rejection. ENTRY must always fail closed.
RISK_REDUCTION_KINDS = frozenset(
    {ActionKind.MARKET_CLOSE, ActionKind.PLACE_STOP, ActionKind.PLACE_TP}
)
CONDITIONAL_TYPES = {"STOP_MARKET", "TAKE_PROFIT_MARKET"}

# Backward-compatible private aliases used by tests and diagnostics.
_observe_order = observe_order
_safe_error_category = safe_error_category
_is_unknown_error = is_unknown_error
_resolution_from_order = resolution_from_order
_close_fill_proof = close_fill_proof
_read_position_amount = read_position_amount
_resolve_set_leverage_boot = resolve_set_leverage_boot
_resolve_set_margin_type_boot = resolve_set_margin_type_boot
_resolve_cancel_boot = resolve_cancel_boot


async def _resolve_exchange_outcome(
    client: object,
    account_id: str,
    kind: ActionKind,
    payload: dict[str, object],
    coid: str,
    recovery_context: MarketRecoveryContext | None,
) -> OrderResolution:
    return await _resolve_exchange_outcome_impl(
        client,
        account_id,
        kind,
        payload,
        coid,
        recovery_context,
        query_backoff_s=RECOVERY_QUERY_BACKOFF_S,
    )


async def resolve_boot_unknowns(
    clients: Callable[[str], AsterClient],
    commands: CommandRepo,
    links: OrderLinkRepo | None = None,
    *,
    only_account: str | None = None,
    order_observer: OrderObserver | None = None,
) -> BootResolutionReport:
    """Resolve all in-flight commands; honors module-level ``RECOVERY_QUERY_BACKOFF_S``."""
    return await _resolve_boot_unknowns_impl(
        clients,
        commands,
        links,
        only_account=only_account,
        order_observer=order_observer,
        query_backoff_s=RECOVERY_QUERY_BACKOFF_S,
    )


class CommandResult(NamedTuple):
    command_key: str
    status: str
    error: str | None


@dataclass(slots=True)
class _PlanState:
    cached_decision: AttributionDecision | None = None


@dataclass(frozen=True, slots=True)
class _PreparedOrder:
    attempt: int
    coid: str
    req: PlaceOrderRequest
    recovery_context: MarketRecoveryContext | None


def _dec_or_none(raw: str | None) -> Decimal | None:
    return Decimal(raw) if raw is not None else None


def _payload_for(action: ExecutionAction) -> PlaceOrderRequest:
    p = action.payload
    kind = action.kind
    if kind in (ActionKind.SET_LEVERAGE, ActionKind.SET_MARGIN_TYPE, ActionKind.ADJUST_MARGIN):
        raise ValueError(f"{kind.value} is not an order")
    pos_side = PosSide(p["positionSide"]) if "positionSide" in p else PosSide.BOTH
    order_type = p.get("type", "MARKET")
    return PlaceOrderRequest(
        symbol=p["symbol"],
        side=Side(p["side"]),
        type=order_type,
        quantity=_dec_or_none(p.get("quantity")),
        price=_dec_or_none(p.get("price")),
        stop_price=_dec_or_none(p.get("stopPrice")),
        reduce_only=p.get("reduceOnly") == "true",
        close_position=p.get("closePosition") == "true",
        position_side=pos_side,
        new_client_order_id=action.client_order_id or "",
        new_order_resp_type=p.get("newOrderRespType", "ACK"),
        working_type=p.get("workingType"),
    )


def _with_coid(req: PlaceOrderRequest, coid: str) -> PlaceOrderRequest:
    return dataclasses.replace(req, new_client_order_id=coid)


def _apply_attribution(
    req: PlaceOrderRequest, attribution: BuilderAttribution | None
) -> PlaceOrderRequest:
    if attribution is None:
        return req
    return dataclasses.replace(req, builder=attribution.builder, fee_rate=attribution.fee_rate)


def _check_action_dependencies(
    action: ExecutionAction,
    completed_by_planner_coid: dict[str, CommandResult],
    completed_by_action_id: dict[str, CommandResult],
) -> str | None:
    """Verify planner COID and action-id prerequisites independently."""
    for dep_id, completed in (
        (action.depends_on_client_order_id, completed_by_planner_coid),
        (action.depends_on_action_id, completed_by_action_id),
    ):
        if dep_id is None:
            continue
        dependency = completed.get(dep_id)
        if dependency is None:
            return f"missing dependency {dep_id}"
        if dependency.status != "CONFIRMED":
            return f"dependency status={dependency.status}"
    return None


def command_key_of(plan: ExecutionPlan, action: ExecutionAction) -> str:
    """Identity of a desired-state TRANSITION, not just the payload."""
    canonical = json.dumps(action.payload, sort_keys=True, separators=(",", ":"))
    trade = action.trade_id if action.trade_id is not None else plan.trade_id
    raw = (
        f"{plan.account_id}|{trade}|{plan.operation_id}|"
        f"{action.kind.value}|{action.revision}|{canonical}"
    )
    return hashlib.sha256(raw.encode()).hexdigest()[:24]


class Executor:
    def __init__(
        self,
        clients: Callable[[str], AsterClient],
        commands: CommandRepo,
        links: OrderLinkRepo,
        locks: dict[str, asyncio.Lock],
        settings: SettingsRepo | None = None,
        on_confirmed: Callable[..., Awaitable[None]] | None = None,
        attribution_provider: Any | None = None,
        builder_invalidator: Callable[[str], Awaitable[None]] | None = None,
        order_observer: OrderObserver | None = None,
    ) -> None:
        self._clients = clients
        self._commands = commands
        self._links = links
        self._locks = locks
        self._settings = settings
        self._on_confirmed = on_confirmed
        self._attribution_provider = attribution_provider
        self._builder_invalidator = builder_invalidator
        self._order_observer = order_observer
        self._mutation_owners: dict[str, asyncio.Task] = {}
        self._last_runtime_resolution: dict[str, float] = {}
        self._confirmed_callback_accepts_key = self._callback_accepts_command_key(on_confirmed)

    @staticmethod
    def _callback_accepts_command_key(
        callback: Callable[..., Awaitable[None]] | None,
    ) -> bool:
        if callback is None:
            return False
        try:
            signature = inspect.signature(callback)
        except (TypeError, ValueError):
            return True
        positional = [
            parameter
            for parameter in signature.parameters.values()
            if parameter.kind
            in (inspect.Parameter.POSITIONAL_ONLY, inspect.Parameter.POSITIONAL_OR_KEYWORD)
        ]
        has_varargs = any(
            parameter.kind == inspect.Parameter.VAR_POSITIONAL
            for parameter in signature.parameters.values()
        )
        return has_varargs or len(positional) >= 3

    async def _notify_confirmed(
        self, account_id: str, action: ExecutionAction, command_key: str
    ) -> None:
        if self._on_confirmed is None:
            return
        try:
            if self._confirmed_callback_accepts_key:
                await self._on_confirmed(account_id, action, command_key)
            else:
                await self._on_confirmed(account_id, action)
        except Exception as exc:  # noqa: BLE001 - observer/notification isolation
            log.error(
                "confirmed callback failed (account_id=%s command_key=%s error=%s)",
                account_id,
                command_key,
                safe_error_category(exc),
            )

    async def submit(
        self, plan: ExecutionPlan, *, client: AsterClient | None = None
    ) -> list[CommandResult]:
        """Execute one plan under the account mutation lock."""
        async with self._mutation_guard(plan.account_id):
            return await self._submit_locked(plan, client=client)

    async def resolve_in_flight(
        self,
        account_id: str,
        *,
        client: AsterClient,
    ) -> BootResolutionReport:
        """Resolve one follower's unsettled journal rows with all observers wired."""
        now = asyncio.get_running_loop().time()
        last = self._last_runtime_resolution.get(account_id)
        if last is not None and now - last < RUNTIME_RESOLUTION_INTERVAL_S:
            return BootResolutionReport()
        report = await resolve_boot_unknowns(
            lambda _account_id: client,
            self._commands,
            self._links,
            only_account=account_id,
            order_observer=self._order_observer,
        )
        self._last_runtime_resolution[account_id] = now
        return report

    async def submit_under_mutation_lock(
        self, plan: ExecutionPlan, *, client: AsterClient | None = None
    ) -> list[CommandResult]:
        """Submit using a mutation lock already held by the current task."""
        owner = self._mutation_owners.get(plan.account_id)
        if owner is not asyncio.current_task():
            raise RuntimeError(
                "submit_under_mutation_lock requires the current task to hold mutation_context"
            )
        return await self._submit_locked(plan, client=client)

    async def _submit_locked(
        self, plan: ExecutionPlan, *, client: AsterClient | None = None
    ) -> list[CommandResult]:
        ids = [a.action_id for a in plan.actions if a.action_id is not None]
        if len(ids) != len(set(ids)):
            raise ValueError("duplicate execution action_id")
        results: list[CommandResult] = []
        completed_by_planner_coid: dict[str, CommandResult] = {}
        completed_by_action_id: dict[str, CommandResult] = {}
        state = _PlanState()

        for action in sorted(plan.actions, key=lambda a: a.priority):
            blocked_reason = _check_action_dependencies(
                action, completed_by_planner_coid, completed_by_action_id
            )
            if blocked_reason is not None:
                key = command_key_of(plan, action)
                results.append(CommandResult(key, "BLOCKED", blocked_reason))
                continue
            handler = _ACTION_HANDLERS[action.kind]
            result = await handler(self, plan, action, state, client)
            results.append(result)
            if action.client_order_id is not None:
                completed_by_planner_coid[action.client_order_id] = result
            if action.action_id is not None:
                completed_by_action_id[action.action_id] = result
        return results

    async def wait_until_idle(self, account_id: str) -> None:
        """Wait until the account mutation sequence currently in progress ends."""
        lock = self._locks.setdefault(account_id, asyncio.Lock())
        async with lock:
            return

    @asynccontextmanager
    async def mutation_context(self, account_id: str):
        """Hold the executor's public per-account mutation barrier."""
        async with self._mutation_guard(account_id):
            yield

    @asynccontextmanager
    async def _mutation_guard(self, account_id: str):
        if self._mutation_owners.get(account_id) is asyncio.current_task():
            yield
            return
        lock = self._locks.setdefault(account_id, asyncio.Lock())
        async with lock:
            task = asyncio.current_task()
            previous = self._mutation_owners.get(account_id)
            self._mutation_owners[account_id] = task
            try:
                yield
            finally:
                if previous is None:
                    self._mutation_owners.pop(account_id, None)
                else:
                    self._mutation_owners[account_id] = previous

    # --- attribution helpers ----------------------------------------------------

    async def _resolve_attribution(self, account_id: str) -> AttributionDecision:
        provider = self._attribution_provider
        if provider is None:
            return AttributionDecision(kind=AttributionKind.DIRECT)
        try:
            resolve = getattr(provider, "resolve", None)
            decision = (
                await resolve(account_id) if callable(resolve) else await provider(account_id)
            )
        except Exception:
            log.warning("builder attribution resolve failed account_id=%s", account_id)
            return AttributionDecision(
                kind=AttributionKind.BUILDER_UNAVAILABLE, reason="lookup-failed"
            )
        if not isinstance(decision, AttributionDecision):
            return AttributionDecision(
                kind=AttributionKind.BUILDER_UNAVAILABLE, reason="lookup-failed"
            )
        return decision

    async def _submit_attributed_order(
        self,
        plan: ExecutionPlan,
        action: ExecutionAction,
        state: _PlanState,
        client: AsterClient | None,
    ) -> CommandResult:
        if state.cached_decision is None:
            state.cached_decision = await self._resolve_attribution(plan.account_id)
        decision = state.cached_decision
        if (
            decision.kind == AttributionKind.BUILDER_UNAVAILABLE
            and action.kind == ActionKind.MARKET_OPEN
        ):
            return await self._builder_block_entry(plan, action, decision)
        if decision.kind == AttributionKind.BUILDER_VALID:
            assert decision.attribution is not None
            result, builder_rejected = await self._submit_order(
                plan, action, client=client, attribution=decision.attribution
            )
            if builder_rejected:
                state.cached_decision = AttributionDecision(
                    kind=AttributionKind.BUILDER_UNAVAILABLE,
                    reason="builder-rejected",
                )
            return result

        is_fallback = decision.kind == AttributionKind.BUILDER_UNAVAILABLE
        result, builder_rejected = await self._submit_order(plan, action, client=client)
        if builder_rejected:
            state.cached_decision = AttributionDecision(
                kind=AttributionKind.BUILDER_UNAVAILABLE,
                reason="builder-rejected",
            )
        if is_fallback and action.kind in RISK_REDUCTION_KINDS:
            await self._flag_builder_fallback(plan, result.command_key, action)
        return result

    async def _builder_block_entry(
        self, plan: ExecutionPlan, action: ExecutionAction, decision: AttributionDecision
    ) -> CommandResult:
        del decision
        key = command_key_of(plan, action)
        existing = await self._commands.get(key)
        if existing is not None:
            status = str(existing["status"])
            if status == "CONFIRMED":
                return CommandResult(key, status, None)
            if status in ("SENDING", "UNKNOWN", "SUBMITTED"):
                return CommandResult(key, status, "boot resolution required")
        reason = "builder-unavailable:entry-blocked"
        await self._upsert_pending(plan, action, key, existing, coid=None)
        await self._commands.set_status(key, "FAILED", last_error=reason)
        if self._settings is not None:
            await self._settings.set_flag("degraded", f"{plan.account_id}:{key}:{reason}")
        log.error("command %s blocked: %s", key, reason)
        return CommandResult(key, "FAILED", reason)

    async def _flag_builder_fallback(
        self, plan: ExecutionPlan, command_key: str, action: ExecutionAction
    ) -> None:
        reason = f"builder-fallback:{action.kind.value}"
        if self._settings is not None:
            await self._settings.set_flag("degraded", f"{plan.account_id}:{command_key}:{reason}")
        log.warning("command %s builder fallback: %s", command_key, reason)

    async def _invalidate_builder_proof(self, account_id: str) -> None:
        try:
            if self._builder_invalidator is not None:
                await self._builder_invalidator(account_id)
                return
            provider = self._attribution_provider
            invalidate = getattr(provider, "invalidate", None)
            if callable(invalidate):
                await invalidate(account_id)
            else:
                log.warning("builder proof invalidation unavailable account_id=%s", account_id)
        except Exception:
            log.warning("builder proof invalidation failed account_id=%s", account_id)

    async def _flag_builder_rejection(
        self, plan: ExecutionPlan, command_key: str, action: ExecutionAction, exc: AsterError
    ) -> None:
        reason = f"builder-rejected:{action.kind.value}:{exc.code}"
        if self._settings is not None:
            await self._settings.set_flag("degraded", f"{plan.account_id}:{command_key}:{reason}")
        log.warning("command %s builder rejected: %s", command_key, reason)

    # --- individual command kinds -----------------------------------------------

    async def _upsert_pending(
        self,
        plan: ExecutionPlan,
        action: ExecutionAction,
        key: str,
        existing: Any,
        *,
        coid: str | None,
    ) -> None:
        if existing is None:
            await self._commands.insert(
                key,
                plan.account_id,
                action.trade_id if action.trade_id is not None else plan.trade_id,
                action.kind.value,
                json.dumps(action.payload, sort_keys=True),
                action.priority,
                coid,
                plan.operation_id,
            )
        else:
            await self._commands.set_status(key, "PENDING", client_order_id=coid)

    async def _submit_config_write(
        self,
        plan: ExecutionPlan,
        action: ExecutionAction,
        *,
        client: AsterClient | None,
        label: str,
        resolver: Callable[..., Awaitable[str]],
        apply_fn: Callable[[AsterClient], Awaitable[Any]],
        verify_after: bool,
    ) -> CommandResult:
        key = command_key_of(plan, action)
        existing = await self._commands.get(key)
        resolved_client = self._client_for(plan, client)
        if existing is not None and existing["status"] in (
            "SENDING",
            "UNKNOWN",
            "SUBMITTED",
            "CONFIRMED",
        ):
            outcome = await resolver(lambda _: resolved_client, self._commands, existing)
            if outcome == "confirmed":
                return CommandResult(key, "CONFIRMED", None)
            if outcome != "not_applied":
                reason = f"{label} read unavailable"
                await self._commands.set_status(key, "UNKNOWN", last_error=reason)
                return CommandResult(key, "UNKNOWN", reason)
        await self._upsert_pending(plan, action, key, existing, coid=None)
        await self._commands.set_status(key, "SENDING")
        try:
            await apply_fn(resolved_client)
        except AsterError as exc:
            if exc.code in UNKNOWN_CODES or exc.http_status in {503, 504}:
                return await self._mark_unresolved(plan, key, "UNKNOWN", f"{label} outcome unknown")
            return await self._fail(plan, key, exc)
        except (TimeoutError, OSError):
            return await self._mark_unresolved(
                plan, key, "UNKNOWN", f"{label} transport outcome unknown"
            )
        if verify_after:
            refreshed = await self._commands.get(key)
            assert refreshed is not None
            outcome = await resolver(lambda _: resolved_client, self._commands, refreshed)
            if outcome != "confirmed":
                reason = f"{label} not verified"
                await self._commands.set_status(key, "UNKNOWN", last_error=reason)
                return CommandResult(key, "UNKNOWN", reason)
        else:
            await self._commands.set_status(key, "CONFIRMED")
        await self._notify_confirmed(plan.account_id, action, key)
        return CommandResult(key, "CONFIRMED", None)

    async def _submit_leverage(
        self,
        plan: ExecutionPlan,
        action: ExecutionAction,
        *,
        client: AsterClient | None = None,
    ) -> CommandResult:
        return await self._submit_config_write(
            plan,
            action,
            client=client,
            label="leverage",
            resolver=resolve_set_leverage_boot,
            apply_fn=lambda c: c.set_leverage(
                plan.account_id, action.payload["symbol"], int(action.payload["leverage"])
            ),
            verify_after=False,
        )

    async def _submit_margin_type(
        self,
        plan: ExecutionPlan,
        action: ExecutionAction,
        *,
        client: AsterClient | None = None,
    ) -> CommandResult:
        return await self._submit_config_write(
            plan,
            action,
            client=client,
            label="margin-type",
            resolver=resolve_set_margin_type_boot,
            apply_fn=lambda c: c.set_margin_type(
                plan.account_id, action.payload["symbol"], action.payload["marginType"]
            ),
            verify_after=True,
        )

    async def _submit_adjust_margin(
        self,
        plan: ExecutionPlan,
        action: ExecutionAction,
        *,
        client: AsterClient | None = None,
    ) -> CommandResult:
        key = command_key_of(plan, action)
        existing = await self._commands.get(key)
        resolved_client = self._client_for(plan, client)
        if existing is not None:
            status = str(existing["status"])
            if status == "CONFIRMED":
                return CommandResult(key, "CONFIRMED", None)
            if status in ("SENDING", "UNKNOWN", "SUBMITTED"):
                outcome = await resolve_adjust_margin_boot(
                    lambda _: resolved_client, self._commands, existing
                )
                if outcome == "confirmed":
                    return CommandResult(key, "CONFIRMED", None)
                if outcome != "not_applied":
                    reason = "adjust-margin resolution unresolved"
                    await self._commands.set_status(key, "UNKNOWN", last_error=reason)
                    return CommandResult(key, "UNKNOWN", reason)

        symbol = action.payload["symbol"]
        amount = Decimal(str(action.payload["amount"]))
        is_add = str(action.payload.get("type", "1")) == "1"
        raw_ps = action.payload.get("positionSide")
        pos_side = PosSide(raw_ps) if raw_ps else action.position_side
        pos_side_arg = pos_side.value if pos_side != PosSide.BOTH else None

        await self._upsert_pending(plan, action, key, existing, coid=None)
        recovery_json: str | None = None
        try:
            rows = await resolved_client.position_risk(plan.account_id, symbol=symbol)
            pre_margin: Decimal | None = None
            for row in rows:
                if (
                    str(getattr(row, "symbol", symbol)) == symbol
                    and getattr(row, "position_side", PosSide.BOTH) == pos_side
                    and Decimal(str(getattr(row, "position_amt", 0))) != 0
                ):
                    pre_margin = row_isolated_collateral(row)
                    break
            if pre_margin is None:
                return await self._degrade(plan, key, "pre-margin-unavailable:position-missing")
            signed_delta = amount if is_add else -amount
            recovery_json = json.dumps(
                {
                    "symbol": symbol,
                    "position_side": pos_side.value,
                    "pre_isolated_margin": format(pre_margin, "f"),
                    "expected_delta": format(signed_delta, "f"),
                },
                sort_keys=True,
                separators=(",", ":"),
            )
        except Exception as exc:  # noqa: BLE001 - no mutation sent yet
            reason = f"pre-margin-unavailable:{safe_error_category(exc)}"
            return await self._degrade(plan, key, reason)

        await self._commands.set_status(
            key,
            "SENDING",
            bump_attempts=True,
            recovery_context=recovery_json,
        )
        try:
            await resolved_client.modify_position_margin(
                plan.account_id,
                symbol,
                amount,
                add=is_add,
                position_side=pos_side_arg,
            )
        except AsterError as exc:
            if is_unknown_error(exc):
                return await self._mark_unresolved(
                    plan, key, "UNKNOWN", "adjust-margin outcome unknown"
                )
            return await self._fail(plan, key, exc)
        except (TimeoutError, OSError):
            return await self._mark_unresolved(
                plan, key, "UNKNOWN", "adjust-margin transport outcome unknown"
            )
        await self._commands.set_status(key, "CONFIRMED")
        await self._notify_confirmed(plan.account_id, action, key)
        return CommandResult(key, "CONFIRMED", None)

    async def _submit_cancel(
        self,
        plan: ExecutionPlan,
        action: ExecutionAction,
        *,
        client: AsterClient | None = None,
    ) -> CommandResult:
        key = command_key_of(plan, action)
        existing = await self._commands.get(key)
        if existing is not None and existing["status"] in ("SENDING", "UNKNOWN"):
            outcome = await resolve_cancel_boot(
                lambda _: self._client_for(plan, client), self._commands, existing
            )
            if outcome == "confirmed":
                return CommandResult(key, "CONFIRMED", None)
            if outcome != "not_applied":
                return CommandResult(key, str(existing["status"]), "boot resolution required")
        if existing is not None and existing["status"] in ("CONFIRMED", "SUBMITTED"):
            return CommandResult(key, str(existing["status"]), None)
        await self._upsert_pending(plan, action, key, existing, coid=None)
        await self._commands.set_status(key, "SENDING")
        symbol = action.payload["symbol"]
        coid = action.payload["origClientOrderId"]
        try:
            order = await self._client_for(plan, client).cancel_order(
                plan.account_id, symbol, orig_client_order_id=coid
            )
        except AsterError as exc:
            if exc.code == -2011:  # already canceled/unknown -> treat as done
                safe_error = f"-2011:{safe_error_category(exc)}"
                await self._commands.set_status(key, "CONFIRMED", last_error=safe_error)
                await self._notify_confirmed(plan.account_id, action, key)
                return CommandResult(key, "CONFIRMED", safe_error)
            if is_unknown_error(exc):
                return await self._mark_unresolved(plan, key, "UNKNOWN", "cancel outcome unknown")
            return await self._fail(plan, key, exc)
        except (TimeoutError, OSError):
            return await self._mark_unresolved(
                plan, key, "UNKNOWN", "cancel transport outcome unknown"
            )
        await observe_order(self._order_observer, plan.account_id, key, action.kind.value, order)
        await self._commands.set_status(key, "CONFIRMED")
        await self._notify_confirmed(plan.account_id, action, key)
        return CommandResult(key, "CONFIRMED", None)

    async def _submit_order(
        self,
        plan: ExecutionPlan,
        action: ExecutionAction,
        *,
        client: AsterClient | None = None,
        attribution: BuilderAttribution | None = None,
    ) -> tuple[CommandResult, bool]:
        """Prepare, submit with Builder fallback, and reconcile unknown order outcomes."""
        key = command_key_of(plan, action)
        prepared = await self._prepare_order_submission(
            plan, action, key, client=client, attribution=attribution
        )
        if isinstance(prepared, CommandResult):
            return prepared, False
        return await self._attempt_order_with_builder_fallback(
            plan, action, key, prepared, client=client, attribution=attribution
        )

    async def _prepare_order_submission(
        self,
        plan: ExecutionPlan,
        action: ExecutionAction,
        key: str,
        *,
        client: AsterClient | None,
        attribution: BuilderAttribution | None,
    ) -> _PreparedOrder | CommandResult:
        existing = await self._commands.get(key)
        if existing is not None:
            status = str(existing["status"])
            if status == "CONFIRMED":
                return CommandResult(key, status, None)
            if status in ("SENDING", "UNKNOWN", "SUBMITTED"):
                recovered = await self._recover_in_flight(
                    plan, action, key, existing, client=client
                )
                if recovered is not None:
                    return recovered
                existing = await self._commands.get(key)

        if action.kind == ActionKind.MARKET_OPEN:
            for pending in await self._commands.in_flight(plan.account_id):
                if pending["command_key"] == key:
                    continue
                payload = json.loads(str(pending["payload"]))
                if payload.get("symbol") == action.symbol or pending["kind"] in {
                    ActionKind.MARKET_OPEN.value,
                    ActionKind.MARKET_CLOSE.value,
                    ActionKind.SET_LEVERAGE.value,
                    ActionKind.SET_MARGIN_TYPE.value,
                    ActionKind.ADJUST_MARGIN.value,
                }:
                    return CommandResult(key, "BLOCKED", "unresolved account exposure")

        attempts = int(existing["attempts"]) if existing is not None else 0
        attempt = attempts + 1
        coid = "ct" + key + (f"r{attempt}" if attempt > 1 else "")
        await self._upsert_pending(plan, action, key, existing, coid=coid)

        base_req = _payload_for(action)
        recovery_context: MarketRecoveryContext | None = None
        if action.kind in MARKET_KINDS:
            try:
                recovery_context = await self._capture_market_recovery_context(
                    plan, base_req, client=client
                )
            except Exception as exc:  # noqa: BLE001 - no mutation has left yet
                reason = f"pre-position-unavailable:{safe_error_category(exc)}"
                return await self._degrade(plan, key, reason)

        req = _apply_attribution(_with_coid(base_req, coid), attribution)
        return _PreparedOrder(
            attempt=attempt, coid=coid, req=req, recovery_context=recovery_context
        )

    async def _attempt_order_with_builder_fallback(
        self,
        plan: ExecutionPlan,
        action: ExecutionAction,
        key: str,
        prepared: _PreparedOrder,
        *,
        client: AsterClient | None,
        attribution: BuilderAttribution | None,
    ) -> tuple[CommandResult, bool]:
        symbol = action.payload["symbol"]
        attempt = prepared.attempt
        coid = prepared.coid
        req = prepared.req
        recovery_context = prepared.recovery_context
        current_attribution = attribution
        builder_invalidated = False
        percent_price_retried = False

        while True:
            await self._commands.set_status(
                key,
                "SENDING",
                bump_attempts=True,
                client_order_id=coid,
                recovery_context=(
                    recovery_context.to_json() if recovery_context is not None else None
                ),
            )
            order = None
            try:
                order = await self._client_for(plan, client).place_order(plan.account_id, req)
            except AsterError as exc:
                if current_attribution is not None and is_builder_attribution_rejection(exc):
                    await self._invalidate_builder_proof(plan.account_id)
                    builder_invalidated = True
                    current_attribution = None
                    if action.kind in RISK_REDUCTION_KINDS:
                        await self._flag_builder_rejection(plan, key, action, exc)
                        attempt += 1
                        coid = "ct" + key + f"r{attempt}"
                        req = _with_coid(_payload_for(action), coid)
                        continue
                    return await self._fail(plan, key, exc), True
                if exc.code == -2022 and await self._close_is_already_flat(
                    plan, action, client=client
                ):
                    message = f"already-flat:-2022:{safe_error_category(exc)}"
                    await self._commands.set_status(
                        key, "CONFIRMED", last_error=message, executed_qty=Decimal(0)
                    )
                    await self._notify_confirmed(plan.account_id, action, key)
                    return CommandResult(key, "CONFIRMED", message), builder_invalidated
                if (
                    exc.code == PERCENT_PRICE_CODE
                    and action.kind == ActionKind.MARKET_CLOSE
                    and not percent_price_retried
                ):
                    percent_price_retried = True
                    await asyncio.sleep(PERCENT_PRICE_CLOSE_RETRY_DELAY_S)
                    attempt += 1
                    coid = "ct" + key + f"r{attempt}"
                    req = _with_coid(req, coid)
                    await self._commands.set_status(
                        key,
                        "PENDING",
                        last_error="retry-percent-price-close",
                        client_order_id=coid,
                    )
                    continue
                if not is_unknown_error(exc):
                    return await self._fail(plan, key, exc), builder_invalidated
            except TimeoutError:
                pass

            if order is None:
                outcome_result = await self._reconcile_unknown_order_outcome(
                    plan,
                    action,
                    key,
                    coid,
                    attempt,
                    recovery_context,
                    client=client,
                )
                if isinstance(outcome_result, CommandResult):
                    return outcome_result, builder_invalidated
                attempt += 1
                coid = "ct" + key + f"r{attempt}"
                req = _with_coid(req, coid)
                await self._commands.set_status(
                    key,
                    "PENDING",
                    last_error=f"proven-not-executed:{outcome_result}",
                    client_order_id=coid,
                )
                continue

            await self._commands.set_status(key, "SUBMITTED", client_order_id=coid)
            confirmed = await self._confirm(plan, key, action, symbol, coid, order, client=client)
            return confirmed, builder_invalidated

    async def _reconcile_unknown_order_outcome(
        self,
        plan: ExecutionPlan,
        action: ExecutionAction,
        key: str,
        coid: str,
        attempt: int,
        recovery_context: MarketRecoveryContext | None,
        *,
        client: AsterClient | None,
    ) -> CommandResult | str:
        """Resolve an unknown send; returns a terminal CommandResult or retry reason string."""
        await self._commands.set_status(
            key, "UNKNOWN", last_error="send-outcome-unknown", client_order_id=coid
        )
        resolution = await _resolve_exchange_outcome(
            self._client_for(plan, client),
            plan.account_id,
            action.kind,
            action.payload,
            coid,
            recovery_context,
        )
        if resolution.order is not None:
            await observe_order(
                self._order_observer,
                plan.account_id,
                key,
                action.kind.value,
                resolution.order,
            )
        if resolution.outcome == ResolutionOutcome.FOUND:
            return await self._complete_resolved_order(
                plan, action, key, coid, resolution, prefix="resolved-unknown"
            )
        if resolution.outcome == ResolutionOutcome.UNRESOLVED:
            return await self._mark_unresolved(plan, key, "UNKNOWN", resolution.reason)
        if attempt >= MAX_ATTEMPTS:
            return await self._degrade(plan, key, f"not-executed:max-attempts:{resolution.reason}")
        return resolution.reason

    async def _close_is_already_flat(
        self,
        plan: ExecutionPlan,
        action: ExecutionAction,
        *,
        client: AsterClient | None = None,
    ) -> bool:
        if action.kind != ActionKind.MARKET_CLOSE:
            return False
        try:
            positions = await self._client_for(plan, client).position_risk(
                plan.account_id, symbol=action.symbol
            )
        except Exception as exc:  # noqa: BLE001 - preserve the original failure
            log.warning(
                "flat-state check failed for %s: %s",
                plan.account_id,
                safe_error_category(exc),
            )
            return False
        wanted_side = action.payload.get("positionSide", PosSide.BOTH.value)
        for position in positions:
            if position.position_side.value == wanted_side:
                return position.position_amt == 0
        return True

    async def _capture_market_recovery_context(
        self,
        plan: ExecutionPlan,
        req: PlaceOrderRequest,
        *,
        client: AsterClient | None = None,
    ) -> MarketRecoveryContext:
        if req.quantity is None or req.quantity <= 0:
            raise ValueError("MARKET recovery requires positive quantity")
        before = await read_position_amount(
            self._client_for(plan, client),
            plan.account_id,
            req.symbol,
            req.position_side,
        )
        expected_delta = req.quantity if req.side == Side.BUY else -req.quantity
        return MarketRecoveryContext(
            symbol=req.symbol,
            position_side=req.position_side,
            pre_position_amt=before,
            expected_delta=expected_delta,
        )

    # --- status transitions -----------------------------------------------------

    async def _recover_in_flight(
        self,
        plan: ExecutionPlan,
        action: ExecutionAction,
        key: str,
        existing,
        *,
        client: AsterClient | None = None,
    ) -> CommandResult | None:
        coid = existing["client_order_id"]
        if not coid:
            return await self._mark_unresolved(
                plan, key, str(existing["status"]), "missing-client-order-id"
            )
        context = MarketRecoveryContext.from_json(existing["recovery_context"])
        resolution = await _resolve_exchange_outcome(
            self._client_for(plan, client),
            plan.account_id,
            action.kind,
            action.payload,
            str(coid),
            context,
        )
        if resolution.order is not None:
            await observe_order(
                self._order_observer,
                plan.account_id,
                key,
                action.kind.value,
                resolution.order,
            )
        if resolution.outcome == ResolutionOutcome.PROVEN_NOT_EXECUTED:
            await self._commands.set_status(
                key,
                "FAILED",
                last_error=f"proven-not-executed:{resolution.reason}",
            )
            return None
        if resolution.outcome == ResolutionOutcome.UNRESOLVED:
            return await self._mark_unresolved(
                plan, key, str(existing["status"]), resolution.reason
            )
        return await self._complete_resolved_order(
            plan, action, key, str(coid), resolution, prefix="recovered-in-flight"
        )

    async def _confirm(
        self,
        plan: ExecutionPlan,
        key: str,
        action: ExecutionAction,
        symbol: str,
        coid: str,
        order,
        *,
        client: AsterClient | None = None,
    ) -> CommandResult:
        await observe_order(self._order_observer, plan.account_id, key, action.kind.value, order)
        conditional = action.kind in (ActionKind.PLACE_STOP, ActionKind.PLACE_TP)
        if not conditional:
            resolution = resolution_from_order(order, "result", market=True)
            if resolution.outcome == ResolutionOutcome.UNRESOLVED:
                await self._record_link(plan, action, coid)
                return await self._mark_unresolved(plan, key, "SUBMITTED", resolution.reason)
            if resolution.outcome == ResolutionOutcome.PROVEN_NOT_EXECUTED:
                await self._commands.set_status(key, "FAILED", last_error=resolution.reason)
                return CommandResult(key, "FAILED", resolution.reason)
            await self._commands.set_status(
                key,
                "CONFIRMED",
                client_order_id=coid,
                executed_qty=close_fill_proof(action.kind, resolution.order),
            )
            await self._record_link(plan, action, coid)
            await self._notify_confirmed(plan.account_id, action, key)
            return CommandResult(key, "CONFIRMED", None)

        # Record order_links provenance as soon as place_order succeeds (before
        # the optional open_orders confirmation read) so a transient read error
        # never drops protective provenance or aborts the rest of the plan.
        await self._record_link(plan, action, coid)
        try:
            open_orders = await self._client_for(plan, client).open_orders(
                plan.account_id, symbol=symbol
            )
        except Exception as exc:  # noqa: BLE001 - keep SUBMITTED for in-flight recovery
            reason = f"confirm-open-orders-failed:{safe_error_category(exc)}"
            log.warning("command %s confirm open_orders failed (%s): %s", key, coid, reason)
            await self._commands.set_status(key, "SUBMITTED", last_error=reason)
            return CommandResult(key, "SUBMITTED", reason)
        if any(o.client_order_id == coid for o in open_orders):
            await self._commands.set_status(key, "CONFIRMED", client_order_id=coid)
            await self._notify_confirmed(plan.account_id, action, key)
            return CommandResult(key, "CONFIRMED", None)
        await self._commands.set_status(key, "SUBMITTED", last_error="not seen in openOrders")
        return CommandResult(key, "SUBMITTED", None)

    async def _complete_resolved_order(
        self,
        plan: ExecutionPlan,
        action: ExecutionAction,
        key: str,
        coid: str,
        resolution: OrderResolution,
        *,
        prefix: str,
    ) -> CommandResult:
        await self._commands.set_status(
            key,
            "CONFIRMED",
            client_order_id=coid,
            last_error=f"{prefix}:{resolution.reason}",
            executed_qty=close_fill_proof(action.kind, resolution.order),
        )
        await self._record_link(plan, action, coid)
        await self._notify_confirmed(plan.account_id, action, key)
        log.info("economic outcome resolved for %s (%s): %s", key, coid, resolution.reason)
        return CommandResult(key, "CONFIRMED", None)

    async def _mark_unresolved(
        self,
        plan: ExecutionPlan,
        key: str,
        status: str,
        reason: str,
    ) -> CommandResult:
        safe_status = status if status in ("SENDING", "SUBMITTED", "UNKNOWN") else "UNKNOWN"
        error = f"resolution-unresolved:{reason}"
        await self._commands.set_status(key, safe_status, last_error=error)
        if self._settings is not None:
            await self._settings.set_flag("degraded", f"{plan.account_id}:{key}:{error}")
        log.error("command %s remains %s: %s", key, safe_status, reason)
        return CommandResult(key, safe_status, error)

    def _client_for(self, plan: ExecutionPlan, client: AsterClient | None) -> AsterClient:
        return client if client is not None else self._clients(plan.account_id)

    async def _fail(self, plan: ExecutionPlan, key: str, exc: AsterError) -> CommandResult:
        error = f"{exc.code}:{safe_error_category(exc)}"
        await self._commands.set_status(key, "FAILED", last_error=error)
        if self._settings is not None:
            await self._settings.set_flag("degraded", f"{plan.account_id}:{key}:{error}")
        log.error("command %s failed: %s", key, error)
        return CommandResult(key, "FAILED", error)

    async def _degrade(self, plan: ExecutionPlan, key: str, reason: str) -> CommandResult:
        await self._commands.set_status(key, "FAILED", last_error=reason)
        if self._settings is not None:
            await self._settings.set_flag("degraded", f"{plan.account_id}:{key}:{reason}")
        log.error("command %s degraded: %s", key, reason)
        return CommandResult(key, "FAILED", reason)

    async def _record_link(self, plan: ExecutionPlan, action: ExecutionAction, coid: str) -> None:
        master_coid = action.replaces_client_order_id
        trade_id = action.trade_id if action.trade_id is not None else plan.trade_id
        await self._links.add(
            trade_id, plan.account_id, action.kind.value, coid, master_coid=master_coid
        )


_ActionHandler = Callable[
    [Executor, ExecutionPlan, ExecutionAction, _PlanState, AsterClient | None],
    Awaitable[CommandResult],
]


async def _handle_cancel(
    executor: Executor,
    plan: ExecutionPlan,
    action: ExecutionAction,
    _state: _PlanState,
    client: AsterClient | None,
) -> CommandResult:
    return await executor._submit_cancel(plan, action, client=client)


async def _handle_leverage(
    executor: Executor,
    plan: ExecutionPlan,
    action: ExecutionAction,
    _state: _PlanState,
    client: AsterClient | None,
) -> CommandResult:
    return await executor._submit_leverage(plan, action, client=client)


async def _handle_margin_type(
    executor: Executor,
    plan: ExecutionPlan,
    action: ExecutionAction,
    _state: _PlanState,
    client: AsterClient | None,
) -> CommandResult:
    return await executor._submit_margin_type(plan, action, client=client)


async def _handle_adjust_margin(
    executor: Executor,
    plan: ExecutionPlan,
    action: ExecutionAction,
    _state: _PlanState,
    client: AsterClient | None,
) -> CommandResult:
    return await executor._submit_adjust_margin(plan, action, client=client)


async def _handle_order(
    executor: Executor,
    plan: ExecutionPlan,
    action: ExecutionAction,
    state: _PlanState,
    client: AsterClient | None,
) -> CommandResult:
    return await executor._submit_attributed_order(plan, action, state, client)


_ACTION_HANDLERS: dict[ActionKind, _ActionHandler] = {
    ActionKind.CANCEL_ORDER: _handle_cancel,
    ActionKind.SET_LEVERAGE: _handle_leverage,
    ActionKind.SET_MARGIN_TYPE: _handle_margin_type,
    ActionKind.ADJUST_MARGIN: _handle_adjust_margin,
    ActionKind.MARKET_OPEN: _handle_order,
    ActionKind.MARKET_CLOSE: _handle_order,
    ActionKind.PLACE_STOP: _handle_order,
    ActionKind.PLACE_TP: _handle_order,
}

__all__ = [
    "BOOT_QUERY_ATTEMPTS",
    "BOOT_QUERY_BACKOFF_S",
    "BootResolutionReport",
    "CONDITIONAL_TYPES",
    "CommandResult",
    "Executor",
    "MARKET_KINDS",
    "MAX_ATTEMPTS",
    "MarketRecoveryContext",
    "NO_FILL_TERMINAL_STATUSES",
    "OrderObserver",
    "OrderResolution",
    "PERCENT_PRICE_CLOSE_RETRY_DELAY_S",
    "PERCENT_PRICE_CODE",
    "RECOVERY_QUERY_ATTEMPTS",
    "RECOVERY_QUERY_BACKOFF_S",
    "RISK_REDUCTION_KINDS",
    "RUNTIME_RESOLUTION_INTERVAL_S",
    "ResolutionOutcome",
    "UNKNOWN_CODES",
    "UNKNOWN_HTTP",
    "command_key_of",
    "resolve_boot_unknowns",
]
