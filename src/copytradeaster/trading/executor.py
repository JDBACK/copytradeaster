"""Durable executor: submits ExecutionPlan DAGs through the persistent SQLite journal."""

from __future__ import annotations

import asyncio
import hashlib
import inspect
import json
from collections.abc import Awaitable, Callable
from contextlib import asynccontextmanager
from typing import Any, NamedTuple

from copytradeaster.aster.trading_api import AsterClient, AsterError
from copytradeaster.domain.models import ActionKind, ExecutionAction, ExecutionPlan
from copytradeaster.logging_utils import get_logger
from copytradeaster.storage.repositories import CommandRepo, OrderLinkRepo, SettingsRepo
from copytradeaster.trading import executor_orders as eo
from copytradeaster.trading import recovery as rec
from copytradeaster.trading import recovery_boot as rec_boot

log = get_logger(__name__)
PERCENT_PRICE_CODE, MAX_ATTEMPTS = eo.PERCENT_PRICE_CODE, eo.MAX_ATTEMPTS
PERCENT_PRICE_CLOSE_RETRY_DELAY_S, RUNTIME_RESOLUTION_INTERVAL_S = 0.5, 1.0
RISK_REDUCTION_KINDS = eo.RISK_REDUCTION_KINDS
BOOT_QUERY_ATTEMPTS, BOOT_QUERY_BACKOFF_S = rec.BOOT_QUERY_ATTEMPTS, rec.BOOT_QUERY_BACKOFF_S
RECOVERY_QUERY_ATTEMPTS = rec.RECOVERY_QUERY_ATTEMPTS
RECOVERY_QUERY_BACKOFF_S = rec.RECOVERY_QUERY_BACKOFF_S
MARKET_KINDS, NO_FILL_TERMINAL_STATUSES = rec.MARKET_KINDS, rec.NO_FILL_TERMINAL_STATUSES
UNKNOWN_CODES, UNKNOWN_HTTP = rec.UNKNOWN_CODES, rec.UNKNOWN_HTTP
BootResolutionReport, MarketRecoveryContext = rec.BootResolutionReport, rec.MarketRecoveryContext
OrderObserver, OrderResolution = rec.OrderObserver, rec.OrderResolution
ResolutionOutcome = rec.ResolutionOutcome
_payload_for, _with_coid = eo.payload_for, eo.with_coid
_IN_FLIGHT_ALL = ("SENDING", "UNKNOWN", "SUBMITTED", "CONFIRMED")


async def _resolve_exchange_outcome(*args: Any, **kwargs: Any) -> rec.OrderResolution:
    kwargs.setdefault("query_backoff_s", RECOVERY_QUERY_BACKOFF_S)
    return await rec.resolve_exchange_outcome(*args, **kwargs)


async def resolve_boot_unknowns(
    clients: Callable[[str], AsterClient],
    commands: CommandRepo,
    links: OrderLinkRepo | None = None,
    *,
    only_account: str | None = None,
    order_observer: rec.OrderObserver | None = None,
) -> rec.BootResolutionReport:
    """Resolve all in-flight commands; honors module-level ``RECOVERY_QUERY_BACKOFF_S``."""
    kw = {"only_account": only_account, "order_observer": order_observer}
    q = RECOVERY_QUERY_BACKOFF_S
    return await rec_boot.resolve_boot_unknowns(clients, commands, links, query_backoff_s=q, **kw)


class CommandResult(NamedTuple):
    command_key: str
    status: str
    error: str | None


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
        if (dep := completed.get(dep_id)) is None:
            return f"missing dependency {dep_id}"
        if dep.status != "CONFIRMED":
            return f"dependency status={dep.status}"
    return None


def command_key_of(plan: ExecutionPlan, action: ExecutionAction) -> str:
    """Deterministic identity of a desired-state transition."""
    canonical = json.dumps(action.payload, sort_keys=True, separators=(",", ":"))
    trade = action.trade_id if action.trade_id is not None else plan.trade_id
    parts = (plan.account_id, trade, plan.operation_id, action.kind.value, action.revision)
    return hashlib.sha256("|".join(map(str, (*parts, canonical))).encode()).hexdigest()[:24]


_CONFIG_WRITES = {
    ActionKind.SET_LEVERAGE: (
        "leverage",
        rec_boot.resolve_set_leverage_boot,
        lambda c, aid, p: c.set_leverage(aid, p["symbol"], int(p["leverage"])),
        False,
    ),
    ActionKind.SET_MARGIN_TYPE: (
        "margin-type",
        rec_boot.resolve_set_margin_type_boot,
        lambda c, aid, p: c.set_margin_type(aid, p["symbol"], p["marginType"]),
        True,
    ),
}


class Executor:
    """Per-account serialized ExecutionPlan executor backed by the SQLite command journal."""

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
        self._clients, self._commands, self._links = clients, commands, links
        self._locks, self._settings, self._on_confirmed = locks, settings, on_confirmed
        self._attribution_provider = attribution_provider
        self._builder_invalidator, self._order_observer = builder_invalidator, order_observer
        self._mutation_owners: dict[str, asyncio.Task[Any] | None] = {}
        self._last_runtime_resolution: dict[str, float] = {}
        self._confirmed_callback_accepts_key = self._callback_accepts_command_key(on_confirmed)

    @staticmethod
    def _callback_accepts_command_key(cb: Callable[..., Awaitable[None]] | None) -> bool:
        if cb is None:
            return False
        try:
            params = list(inspect.signature(cb).parameters.values())
        except (TypeError, ValueError):
            return True
        k = inspect.Parameter
        pos = (k.POSITIONAL_ONLY, k.POSITIONAL_OR_KEYWORD)
        return (
            any(p.kind == k.VAR_POSITIONAL for p in params)
            or sum(p.kind in pos for p in params) >= 3
        )

    async def _notify_confirmed(self, aid: str, action: ExecutionAction, key: str) -> None:
        if self._on_confirmed is None:
            return
        try:
            args = (aid, action, key) if self._confirmed_callback_accepts_key else (aid, action)
            await self._on_confirmed(*args)
        except Exception as exc:
            cat = rec.safe_error_category(exc)
            log.error("confirmed callback failed (%s %s %s)", aid, key, cat)

    async def submit(
        self, plan: ExecutionPlan, *, client: AsterClient | None = None
    ) -> list[CommandResult]:
        """Execute one plan under the account mutation lock."""
        async with self.mutation_context(plan.account_id):
            return await self._submit_locked(plan, client=client)

    async def resolve_in_flight(
        self, account_id: str, *, client: AsterClient
    ) -> BootResolutionReport:
        """Resolve one follower's unsettled journal rows with all observers wired."""
        now = asyncio.get_running_loop().time()
        last = self._last_runtime_resolution.get(account_id)
        if last is not None and now - last < RUNTIME_RESOLUTION_INTERVAL_S:
            return BootResolutionReport()
        kw = {"only_account": account_id, "order_observer": self._order_observer}
        report = await resolve_boot_unknowns(lambda _aid: client, self._commands, self._links, **kw)
        self._last_runtime_resolution[account_id] = now
        return report

    async def submit_under_mutation_lock(
        self, plan: ExecutionPlan, *, client: AsterClient | None = None
    ) -> list[CommandResult]:
        """Submit using a mutation lock already held by the current task."""
        if self._mutation_owners.get(plan.account_id) is not asyncio.current_task():
            msg = "submit_under_mutation_lock requires the current task to hold mutation_context"
            raise RuntimeError(msg)
        return await self._submit_locked(plan, client=client)

    async def _submit_locked(
        self, plan: ExecutionPlan, *, client: AsterClient | None = None
    ) -> list[CommandResult]:
        ids = [a.action_id for a in plan.actions if a.action_id is not None]
        if len(ids) != len(set(ids)):
            raise ValueError("duplicate execution action_id")
        results, by_coid, by_aid = [], {}, {}
        delay = PERCENT_PRICE_CLOSE_RETRY_DELAY_S
        session = eo.OrderSession(
            self, plan, client, CommandResult, _resolve_exchange_outcome, delay
        )
        for action in sorted(plan.actions, key=lambda a: a.priority):
            key = command_key_of(plan, action)
            if (blocked := _check_action_dependencies(action, by_coid, by_aid)) is not None:
                results.append(CommandResult(key, "BLOCKED", blocked))
                continue
            if action.kind == ActionKind.CANCEL_ORDER:
                result = await self._submit_cancel(plan, action, key, client=client)
            elif action.kind == ActionKind.ADJUST_MARGIN:
                result = await self._submit_adjust_margin(plan, action, key, client=client)
            elif action.kind in _CONFIG_WRITES:
                result = await self._submit_config_write(plan, action, key, client=client)
            else:
                result = await session.submit(action, key)
            results.append(result)
            if action.client_order_id is not None:
                by_coid[action.client_order_id] = result
            if action.action_id is not None:
                by_aid[action.action_id] = result
        return results

    async def wait_until_idle(self, account_id: str) -> None:
        """Wait until the account mutation sequence currently in progress ends."""
        async with self._locks.setdefault(account_id, asyncio.Lock()):
            return

    @asynccontextmanager
    async def mutation_context(self, account_id: str):
        """Hold the executor's public per-account mutation barrier."""
        if self._mutation_owners.get(account_id) is asyncio.current_task():
            yield
            return
        async with self._locks.setdefault(account_id, asyncio.Lock()):
            prev = self._mutation_owners.get(account_id)
            self._mutation_owners[account_id] = asyncio.current_task()
            try:
                yield
            finally:
                if prev is None:
                    self._mutation_owners.pop(account_id, None)
                else:
                    self._mutation_owners[account_id] = prev

    async def _upsert_pending(
        self,
        plan: ExecutionPlan,
        action: ExecutionAction,
        key: str,
        existing: Any,
        *,
        coid: str | None,
    ) -> None:
        if existing is not None:
            await self._commands.set_status(key, "PENDING", client_order_id=coid)
            return
        tid = action.trade_id if action.trade_id is not None else plan.trade_id
        raw = json.dumps(action.payload, sort_keys=True)
        head = (key, plan.account_id, tid, action.kind.value, raw)
        await self._commands.insert(*head, action.priority, coid, plan.operation_id)

    async def _confirm_simple(
        self, plan: ExecutionPlan, action: ExecutionAction, key: str, err: str | None = None
    ) -> CommandResult:
        await self._commands.set_status(key, "CONFIRMED", last_error=err)
        await self._notify_confirmed(plan.account_id, action, key)
        return CommandResult(key, "CONFIRMED", err)

    async def _handle_simple_error(
        self, plan: ExecutionPlan, key: str, label: str, exc: BaseException
    ) -> CommandResult:
        if isinstance(exc, AsterError):
            if rec.is_unknown_error(exc):
                return await self._mark_unresolved(plan, key, "UNKNOWN", f"{label} outcome unknown")
            return await self._fail(plan, key, exc)
        reason = f"{label} transport outcome unknown"
        return await self._mark_unresolved(plan, key, "UNKNOWN", reason)

    async def _submit_config_write(
        self, plan: ExecutionPlan, action: ExecutionAction, key: str, *, client: AsterClient | None
    ) -> CommandResult:
        label, resolver, apply_fn, verify_after = _CONFIG_WRITES[action.kind]
        cli, existing = self._client_for(plan, client), await self._commands.get(key)

        async def _unk(reason: str) -> CommandResult:
            await self._commands.set_status(key, "UNKNOWN", last_error=reason)
            return CommandResult(key, "UNKNOWN", reason)

        if existing is not None and existing["status"] in _IN_FLIGHT_ALL:
            outcome = await resolver(lambda _: cli, self._commands, existing)
            if outcome == "confirmed":
                return CommandResult(key, "CONFIRMED", None)
            if outcome != "not_applied":
                return await _unk(f"{label} read unavailable")
        await self._upsert_pending(plan, action, key, existing, coid=None)
        await self._commands.set_status(key, "SENDING")
        try:
            await apply_fn(cli, plan.account_id, action.payload)
        except (AsterError, TimeoutError, OSError) as exc:
            return await self._handle_simple_error(plan, key, label, exc)
        if verify_after:
            assert (ref := await self._commands.get(key)) is not None
            if await resolver(lambda _: cli, self._commands, ref) != "confirmed":
                return await _unk(f"{label} not verified")
            await self._notify_confirmed(plan.account_id, action, key)
            return CommandResult(key, "CONFIRMED", None)
        return await self._confirm_simple(plan, action, key)

    async def _submit_adjust_margin(
        self, plan: ExecutionPlan, action: ExecutionAction, key: str, *, client: AsterClient | None
    ) -> CommandResult:
        return await eo.submit_adjust_margin(self, plan, action, key, CommandResult, client=client)

    async def _submit_cancel(
        self, plan: ExecutionPlan, action: ExecutionAction, key: str, *, client: AsterClient | None
    ) -> CommandResult:
        cli, existing = self._client_for(plan, client), await self._commands.get(key)
        if existing is not None and existing["status"] in ("SENDING", "UNKNOWN"):
            outcome = await rec_boot.resolve_cancel_boot(lambda _: cli, self._commands, existing)
            if outcome == "confirmed":
                return CommandResult(key, "CONFIRMED", None)
            if outcome != "not_applied":
                return CommandResult(key, str(existing["status"]), "boot resolution required")
        if existing is not None and existing["status"] in ("CONFIRMED", "SUBMITTED"):
            return CommandResult(key, str(existing["status"]), None)
        await self._upsert_pending(plan, action, key, existing, coid=None)
        await self._commands.set_status(key, "SENDING")
        sym, orig = action.payload["symbol"], action.payload["origClientOrderId"]
        try:
            order = await cli.cancel_order(plan.account_id, sym, orig_client_order_id=orig)
        except (AsterError, TimeoutError, OSError) as exc:
            if isinstance(exc, AsterError) and exc.code == -2011:  # Aster "Unknown order"
                err = f"-2011:{rec.safe_error_category(exc)}"
                return await self._confirm_simple(plan, action, key, err)
            return await self._handle_simple_error(plan, key, "cancel", exc)
        obs = self._order_observer
        await rec.observe_order(obs, plan.account_id, key, action.kind.value, order)
        return await self._confirm_simple(plan, action, key)

    async def _set_degraded(
        self, plan: ExecutionPlan, key: str, status: str, err: str
    ) -> CommandResult:
        await self._commands.set_status(key, status, last_error=err)
        if self._settings is not None:
            await self._settings.set_flag("degraded", f"{plan.account_id}:{key}:{err}")
        log.error("command %s %s: %s", key, status.lower(), err)
        return CommandResult(key, status, err)

    async def _mark_unresolved(
        self, plan: ExecutionPlan, key: str, status: str, reason: str
    ) -> CommandResult:
        safe = status if status in ("SENDING", "SUBMITTED", "UNKNOWN") else "UNKNOWN"
        return await self._set_degraded(plan, key, safe, f"resolution-unresolved:{reason}")

    def _client_for(self, plan: ExecutionPlan, client: AsterClient | None) -> AsterClient:
        return client if client is not None else self._clients(plan.account_id)

    async def _fail(self, plan: ExecutionPlan, key: str, exc: AsterError) -> CommandResult:
        return await self._degrade(plan, key, f"{exc.code}:{rec.safe_error_category(exc)}")

    async def _degrade(self, plan: ExecutionPlan, key: str, reason: str) -> CommandResult:
        return await self._set_degraded(plan, key, "FAILED", reason)
