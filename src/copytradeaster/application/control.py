"""Transport-neutral emergency flattening workflow with flat-proof reports."""

from __future__ import annotations

import asyncio
import uuid
from collections.abc import Awaitable, Callable, Iterable, Iterator
from contextlib import AbstractAsyncContextManager
from dataclasses import dataclass
from enum import StrEnum
from typing import Protocol

from copytradeaster.domain import models as dm


class EmergencyScope(StrEnum):
    ACCOUNT = "account"
    GLOBAL = "global"


class EmergencyFailure(StrEnum):
    NO_ACCOUNTS = "no_accounts"
    LIFECYCLE_FAILED = "lifecycle_failed"
    SNAPSHOT_FAILED = "snapshot_failed"
    COMMAND_FAILED = "command_failed"
    NOT_FLAT = "not_flat"


@dataclass(frozen=True, slots=True)
class EmergencyAccountReport:
    account_id: str
    success: bool
    passes: int
    flat_proofs: int
    commands_confirmed: int = 0
    failure: EmergencyFailure | None = None


@dataclass(frozen=True, slots=True)
class EmergencyReport:
    operation_id: str
    scope: EmergencyScope
    account_ids: tuple[str, ...]
    success: bool
    passes: int
    flat_proofs: int
    entries_paused: bool
    emergency_active: bool
    accounts: tuple[EmergencyAccountReport, ...]
    failure: EmergencyFailure | None = None


class EmergencyRuntime(Protocol):
    account_id: str
    client: object


class EmergencyLifecycle(Protocol):
    runtime: EmergencyRuntime

    async def snapshot(self) -> dm.AccountState: ...


class EmergencyExecutor(Protocol):
    async def submit_under_mutation_lock(
        self, plan: dm.ExecutionPlan, *, client: object
    ) -> list[object]: ...


class EmergencyState(Protocol):
    async def pause_account(self, account_id: str) -> None: ...
    async def begin_global(self, operation_id: str) -> None: ...
    async def record_result(self, report: EmergencyReport) -> None: ...


LifecycleFactory = Callable[[str], AbstractAsyncContextManager[EmergencyLifecycle]]
Sleep = Callable[[float], Awaitable[None]]


def _protections(pos: dm.PositionState) -> Iterator[dm.ProtectiveOrder]:
    for order in (pos.stop, pos.take_profit, *pos.extra_stops, *pos.extra_tps):
        if order is not None:
            yield order


def build_close_plan(
    account_id: str,
    actual: dm.AccountState,
    targets: Iterable[dm.TargetPosition] | None = None,
    *,
    operation_id: str | None = None,
    revision: int = 0,
) -> dm.ExecutionPlan:
    actions: list[dm.ExecutionAction] = []
    seq = 0
    if targets is None:
        targets = [
            dm.TargetPosition(k, 0, None, None, p.leverage) for k, p in actual.positions.items()
        ]
    for target in sorted(targets, key=lambda t: (t.key.symbol, t.key.pos_side.value)):
        key = target.key
        if (pos := actual.positions.get(key)) is None:
            continue
        for prot in _protections(pos):
            coid = prot.client_order_id
            actions.append(
                dm.ExecutionAction(
                    dm.ActionKind.CANCEL_ORDER,
                    key.symbol,
                    {"symbol": key.symbol, "origClientOrderId": coid},
                    None,
                    coid,
                    1,
                    revision=revision,
                    position_side=key.pos_side,
                )
            )
        if pos.qty == 0:
            continue
        hedge = key.pos_side != dm.PosSide.BOTH
        is_long = key.pos_side == dm.PosSide.LONG if hedge else pos.qty > 0
        payload = {
            "symbol": key.symbol,
            "side": "SELL" if is_long else "BUY",
            "type": "MARKET",
            "quantity": format(abs(pos.qty), "f"),
            "newOrderRespType": "RESULT",
            **({"positionSide": key.pos_side.value} if hedge else {"reduceOnly": "true"}),
        }
        seq += 1
        actions.append(
            dm.ExecutionAction(
                dm.ActionKind.MARKET_CLOSE,
                key.symbol,
                payload,
                f"ct-emergency-{key.symbol}-{seq}",
                None,
                2,
                revision=revision,
                position_side=key.pos_side,
            )
        )
    actions.sort(key=lambda a: a.priority)
    return dm.ExecutionPlan(account_id, None, actions, operation_id=operation_id)


def is_flat_without_orders(actual: dm.AccountState) -> bool:
    return not actual.open_orders and all(
        p.qty == 0 and next(_protections(p), None) is None for p in actual.positions.values()
    )


class EmergencyController:
    def __init__(
        self,
        *,
        lifecycle_factory: LifecycleFactory,
        executor: EmergencyExecutor,
        state: EmergencyState,
        max_passes: int = 5,
        required_flat_proofs: int = 2,
        pass_delay_s: float = 0.25,
        sleep: Sleep = asyncio.sleep,
        operation_id_factory: Callable[[], str] | None = None,
    ) -> None:
        if max_passes <= 0:
            raise ValueError("max_passes must be positive")
        if required_flat_proofs <= 0:
            raise ValueError("required_flat_proofs must be positive")
        if pass_delay_s < 0:
            raise ValueError("pass_delay_s must not be negative")
        self._lifecycle_factory, self._executor, self._state = lifecycle_factory, executor, state
        self._max_passes, self._required_flat_proofs = max_passes, required_flat_proofs
        self._pass_delay_s, self._sleep = pass_delay_s, sleep
        self._operation_id_factory = operation_id_factory or (lambda: uuid.uuid4().hex)

    async def emergency_account(
        self, account_id: str, *, operation_id: str | None = None
    ) -> EmergencyReport:
        return await self._run((account_id,), EmergencyScope.ACCOUNT, operation_id=operation_id)

    async def emergency_global(
        self, account_ids: Iterable[str], *, operation_id: str | None = None
    ) -> EmergencyReport:
        ids = tuple(dict.fromkeys(str(aid) for aid in account_ids))
        return await self._run(ids, EmergencyScope.GLOBAL, operation_id=operation_id)

    async def _run(
        self, account_ids: tuple[str, ...], scope: EmergencyScope, *, operation_id: str | None
    ) -> EmergencyReport:
        op_id = operation_id or self._operation_id_factory()
        is_global = scope == EmergencyScope.GLOBAL
        if is_global:
            await self._state.begin_global(op_id)
        else:
            for aid in account_ids:
                await self._state.pause_account(aid)
        if not account_ids:
            report = EmergencyReport(
                op_id,
                scope,
                (),
                False,
                0,
                0,
                is_global,
                is_global,
                (),
                EmergencyFailure.NO_ACCOUNTS,
            )
            await self._state.record_result(report)
            return report
        reps = tuple(await asyncio.gather(*(self._run_account(aid, op_id) for aid in account_ids)))
        report = EmergencyReport(
            op_id,
            scope,
            account_ids,
            all(r.success for r in reps),
            max((r.passes for r in reps), default=0),
            min((r.flat_proofs for r in reps), default=0),
            True,
            is_global,
            reps,
        )
        await self._state.record_result(report)
        return report

    async def _run_account(self, account_id: str, operation_id: str) -> EmergencyAccountReport:
        passes = proofs = confirmed = 0
        failure: EmergencyFailure | None = None
        try:
            async with self._lifecycle_factory(account_id) as lc:
                for idx in range(1, self._max_passes + 1):
                    passes = idx
                    try:
                        actual = await lc.snapshot()
                    except Exception:
                        failure, proofs = EmergencyFailure.SNAPSHOT_FAILED, 0
                        await self._delay(idx)
                        continue
                    try:
                        plan = build_close_plan(
                            account_id, actual, operation_id=operation_id, revision=idx
                        )
                        if plan.actions:
                            res = await self._executor.submit_under_mutation_lock(
                                plan, client=lc.runtime.client
                            )
                            confirmed += sum(getattr(r, "status", None) == "CONFIRMED" for r in res)
                            if any(getattr(r, "status", None) != "CONFIRMED" for r in res):
                                failure = EmergencyFailure.COMMAND_FAILED
                        verified = await lc.snapshot()
                    except Exception:
                        failure, proofs = EmergencyFailure.COMMAND_FAILED, 0
                        await self._delay(idx)
                        continue
                    if is_flat_without_orders(verified):
                        proofs, failure = proofs + 1, None
                        if proofs >= self._required_flat_proofs:
                            return EmergencyAccountReport(
                                account_id, True, passes, proofs, confirmed
                            )
                    else:
                        proofs, failure = 0, EmergencyFailure.NOT_FLAT
                    await self._delay(idx)
        except Exception:
            failure = EmergencyFailure.LIFECYCLE_FAILED
        return EmergencyAccountReport(
            account_id,
            False,
            passes,
            proofs,
            confirmed,
            failure or EmergencyFailure.LIFECYCLE_FAILED,
        )

    async def _delay(self, pass_index: int) -> None:
        if pass_index < self._max_passes and self._pass_delay_s:
            await self._sleep(self._pass_delay_s)
