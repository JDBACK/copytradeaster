"""Transport-neutral emergency controller tests."""

from __future__ import annotations

from contextlib import asynccontextmanager
from decimal import Decimal as D
from types import SimpleNamespace
from typing import Any

from copytradeaster.application.control import (
    EmergencyController,
    EmergencyFailure,
    build_close_plan,
)
from copytradeaster.domain.models import AccountState, PositionKey, PosSide, ProtectiveOrder, Side
from tests.support import make_position_state


def _flat(aid: str) -> AccountState:
    return AccountState(aid, D(100), {}, [])


def _open(aid: str) -> AccountState:
    pos = make_position_state("BTCUSDT", "0.05")
    return AccountState(aid, D(100), {pos.key: pos}, [])


class _Lifecycle:
    def __init__(self, aid: str, snapshots: list[Any]) -> None:
        self.runtime = SimpleNamespace(account_id=aid, client=object())
        self.snapshots, self.active, self.snapshot_calls = list(snapshots), False, 0

    async def snapshot(self) -> Any:
        assert self.active
        self.snapshot_calls += 1
        val = self.snapshots.pop(0) if self.snapshots else self.snapshots[-1]
        if isinstance(val, BaseException):
            raise val
        return val


class _Executor:
    def __init__(self) -> None:
        self.calls: list[tuple[str, object, object]] = []

    async def submit_under_mutation_lock(self, plan: Any, *, client: Any) -> list[Any]:
        self.calls.append((plan.account_id, client, plan))
        return [SimpleNamespace(status="CONFIRMED") for _ in plan.actions]


class _State:
    def __init__(self) -> None:
        self.account_pauses: list[str] = []
        self.global_begins: list[str] = []
        self.results: list[Any] = []

    async def pause_account(self, aid: str) -> None:
        self.account_pauses.append(aid)

    async def begin_global(self, op_id: str) -> None:
        self.global_begins.append(op_id)

    async def record_result(self, report: Any) -> None:
        self.results.append(report)


def _controller(
    lifecycles: dict[str, _Lifecycle], *, state: Any = None, executor: Any = None
) -> EmergencyController:
    @asynccontextmanager
    async def factory(aid: str):
        lc = lifecycles[aid]
        lc.active = True
        try:
            yield lc
        finally:
            lc.active = False

    return EmergencyController(
        lifecycle_factory=factory,
        executor=executor or _Executor(),
        state=state or _State(),
        pass_delay_s=0,
    )


async def test_global_emergency_isolates_failure_and_requires_two_proofs() -> None:
    lcs = {
        "copyc1": _Lifecycle(
            "copyc1", [_open("copyc1"), _flat("copyc1"), _flat("copyc1"), _flat("copyc1")]
        ),
        "copyc2": _Lifecycle("copyc2", [RuntimeError("secret transport detail")] * 5),
    }
    state, executor = _State(), _Executor()
    report = await _controller(lcs, state=state, executor=executor).emergency_global(
        ["copyc1", "copyc2"]
    )

    assert (report.success, report.entries_paused, report.emergency_active) == (False, True, True)
    assert state.global_begins == [report.operation_id] and state.account_pauses == []
    by_id = {item.account_id: item for item in report.accounts}
    assert by_id["copyc1"].success is True and by_id["copyc1"].flat_proofs == 2
    assert (
        by_id["copyc2"].failure == EmergencyFailure.SNAPSHOT_FAILED and by_id["copyc2"].passes == 5
    )
    assert len(executor.calls) == 1 and executor.calls[0][1] is lcs["copyc1"].runtime.client
    assert all("secret" not in repr(item) for item in report.accounts)


async def test_per_account_emergency_uses_two_proofs_and_unique_operation_ids() -> None:
    state = _State()
    r1 = await _controller(
        {"copyc1": _Lifecycle("copyc1", [_flat("copyc1")] * 4)}, state=state
    ).emergency_account("copyc1")
    r2 = await _controller(
        {"copyc1": _Lifecycle("copyc1", [_flat("copyc1")] * 4)}, state=state
    ).emergency_account("copyc1")
    assert r1.success and r2.success and r1.operation_id != r2.operation_id
    assert (
        r1.passes == r2.passes == 2
        and state.account_pauses == ["copyc1", "copyc1"]
        and state.global_begins == []
    )


def test_control_builder_preserves_cancel_then_reduce_only_shape() -> None:
    stop = ProtectiveOrder(
        "ct-stop", 1, "STOP_MARKET", Side.SELL, D(64000), True, False, "MARK_PRICE"
    )
    pos = make_position_state("BTCUSDT", "0.05", pos_side=PosSide.BOTH, stop=stop)
    plan = build_close_plan(
        "copyc1",
        AccountState("copyc1", D(100), {PositionKey("BTCUSDT", PosSide.BOTH): pos}, []),
        operation_id="op-1",
        revision=1,
    )
    assert [a.kind for a in plan.actions] == ["CANCEL_ORDER", "MARKET_CLOSE"]
    assert plan.actions[1].payload["reduceOnly"] == "true" and plan.operation_id == "op-1"
