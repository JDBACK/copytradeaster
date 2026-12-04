"""End-to-end scenarios over FakeAster + real projector/coordinator/planner/executor."""

from __future__ import annotations

import asyncio
import json
import time
from decimal import Decimal as D
from typing import Any

import pytest

from copytradeaster.app import App
from copytradeaster.aster.trading_api import AsterError
from copytradeaster.domain.models import (
    AccountState,
    ActionKind,
    ExecutionAction,
    ExecutionPlan,
    PositionKey,
    PositionState,
    PosSide,
    RiskPolicy,
    Side,
    SkipReason,
    TargetPosition,
    TargetState,
)
from copytradeaster.master.projector import MasterDelta, MasterProjector, MasterState
from copytradeaster.storage.database import MIGRATIONS, Database
from copytradeaster.storage.repositories import (
    AccountRepo,
    CommandRepo,
    CopyTradeRepo,
    OrderLinkRepo,
    SettingsRepo,
    SyncBasisRepo,
)
from copytradeaster.trading.coordinator import Coordinator, FollowerRuntime
from copytradeaster.trading.executor import Executor, resolve_boot_unknowns
from copytradeaster.trading.planner import build_plan
from copytradeaster.trading.reconciler import ReconcileReport
from tests.integration.fake_aster import (
    FakeAster,
    FakeOrder,
    btc_filters,
    build_e2e_stack,
    order_trade,
    stop_new,
    tp_new,
)

__all__ = ["order_trade", "stop_new", "tp_new"]


def _fill(e: int, qty: str, side: str = "BUY", ap: str = "65000", **kw: Any) -> dict[str, Any]:
    return order_trade(
        E=e, S=side, x="TRADE", X="FILLED", l=qty, z=qty, ap=ap, L=ap, q=kw.pop("q", qty), **kw
    )


def _cancel_stop(e: int, coid: str, sp: str, i: int = 101) -> dict[str, Any]:
    return order_trade(
        E=e, c=coid, x="CANCELED", X="CANCELED", o="STOP_MARKET", ot="STOP_MARKET", sp=sp, i=i
    )


def _fr(coordinator: Coordinator, fid: str = "copyc1") -> FollowerRuntime:
    return next(f for f in coordinator.followers if f.account_id == fid)


async def _recompute(
    coordinator: Coordinator,
    projector: MasterProjector,
    fid: str = "copyc1",
    syms: set[str] | None = None,
    **kw: Any,
) -> None:
    delta = MasterDelta(frozenset(syms or {"*"}), projector.state)
    await coordinator.recompute_follower(_fr(coordinator, fid), delta, **kw)


def _mk_order(
    otype: str,
    coid: str,
    qty: str = "0.02",
    sp: str = "64500",
    *,
    close_pos: bool = False,
    reduce_only: bool = True,
    price: str = "0",
    order_id: int = 901,
    side: Any = Side.SELL,
) -> FakeOrder:
    return FakeOrder(
        "BTCUSDT",
        side,
        otype,
        D(qty),
        D(price),
        D(sp),
        reduce_only=reduce_only,
        close_position=close_pos,
        client_order_id=coid,
        order_id=order_id,
        update_seq=1,
    )


@pytest.fixture
async def env(db: Database):
    fake = FakeAster(fill_price=D("65000"))
    fake.add_account("main", D("100000"))
    fids = ["copyc1", "copyc2", "copyc3", "copyc4"]
    for fid in fids:
        fake.add_account(fid, D("1000"))
        await AccountRepo(db).upsert(fid, "follower", fid, f"0x{fid}")
        await SettingsRepo(db).upsert_policy(RiskPolicy(D("0.01"), 20, D("0.01")), fid)
    deltas: list[MasterDelta] = []
    projector, coordinator = build_e2e_stack(
        db, fake, fids, symbols=["BTCUSDT", "ETHUSDT"], deltas=deltas
    )
    return projector, coordinator, fake, db, deltas, fids


def follower_qty(fake: FakeAster, account_id: str) -> D:
    return fake.positions.get((account_id, "BTCUSDT:BOTH"), D(0))


def follower_qty_all(fake: FakeAster, account_id: str) -> list[tuple[str, str]]:
    return [k for k in fake.positions if k[0] == account_id]


def resting_conditionals(fake: FakeAster, account_id: str) -> list[FakeOrder]:
    prefix = f"{account_id}|"
    return [
        o
        for key, o in fake.orders.items()
        if key.startswith(prefix)
        and o.status == "NEW"
        and o.type in {"STOP_MARKET", "TAKE_PROFIT_MARKET"}
    ]


def follower_stop(fake: FakeAster, account_id: str) -> FakeOrder | None:
    return next(
        (o for o in resting_conditionals(fake, account_id) if o.type == "STOP_MARKET"), None
    )


async def open_master_long(
    projector: MasterProjector, fake: FakeAster, E: int = 1000, qty: str = "1"
) -> None:
    del fake
    await projector.apply_raw(_fill(E, qty))
    await projector.apply_raw(stop_new(E=E + 10, c="m-stop", sp="64500"))


async def test_app_boundary_rejects_pre_snapshot_queued_trade(env) -> None:
    projector, _, fake, db, _, _ = env
    fake.positions[("main", "BTCUSDT:BOTH")] = D("1")
    fake.entry_prices[("main", "BTCUSDT:BOTH")] = D("65000")
    phases: list[str] = []

    class Reconciler:
        async def reconcile(self, _state, reason):
            phases.append(reason)
            return ReconcileReport(per_account={"copyc1": 0})

    class Commands:
        async def in_flight(self):
            return []

    app = App.__new__(App)
    app.master_client, app.projector, app.reconciler, app.commands = (
        fake,
        projector,
        Reconciler(),
        Commands(),
    )
    app.settings, app._ingest_queue = SettingsRepo(db), asyncio.Queue(maxsize=4)
    app._ingest_dropped, app._master_event_seq, app._master_boundary_active = 0, 0, False
    app._stream_connected, app._stream_epoch, app._entry_admission_ready = True, 1, False
    app._stream_ready, app._ready, app._notification_token = (
        asyncio.Event(),
        False,
        "integration-boundary",
    )
    app._emit_notification = lambda **_kw: asyncio.sleep(0)

    app._enqueue(_fill(1000, "1", t=900))
    assert await app._establish_master_boundary("integration") is True
    envelope = app._ingest_queue.get_nowait()
    await app._consume(envelope)
    app._ingest_queue.task_done()

    assert projector.state.positions[PositionKey("BTCUSDT", PosSide.BOTH)].qty == D("1")
    assert phases == ["post-stream-close-only", "post-stream-entry"]
    row = await db.fetchone(
        "SELECT processed_at FROM master_events WHERE event_type='ORDER_TRADE_UPDATE'"
    )
    assert row is not None and row["processed_at"] is not None


class TestOpenAndClose:
    async def test_master_open_copied_with_qty_and_stop(self, env) -> None:
        projector, _c, fake, _db, _d, fids = env
        await open_master_long(projector, fake)
        for fid in fids:
            assert follower_qty(fake, fid) == D("0.019"), fid
            stop = follower_stop(fake, fid)
            assert stop is not None and stop.stop_price == D("64500")
            assert stop.close_position and stop.reduce_only and stop.side.value == "SELL"

    async def test_master_close_flattens_everyone(self, env) -> None:
        projector, _c, fake, _db, _d, fids = env
        await open_master_long(projector, fake)
        await projector.apply_raw(_fill(1200, "1", "SELL", ap="65500", rp="5"))
        await asyncio.sleep(0)
        for fid in fids:
            assert follower_qty(fake, fid) == 0 and follower_stop(fake, fid) is None, fid


class TestMarginMode:
    async def test_isolated_mode_is_mirrored_before_entry_and_reconcile_is_idempotent(
        self, env
    ) -> None:
        projector, coordinator, fake, db, _d, _f = env
        fake.margin_types[("main", "BTCUSDT")] = "ISOLATED"
        await open_master_long(projector, fake)

        fpos = next(r for r in await fake.position_risk("copyc1", "BTCUSDT") if r.position_amt != 0)
        assert fpos.margin_type.upper() == "ISOLATED" and fpos.isolated_margin is not None
        assert fpos.isolated_margin >= D("2") * D("0.019") * D("500") * D("1.001")

        sql = "SELECT kind,status FROM execution_commands WHERE account_id='copyc1' ORDER BY rowid"
        journal = await db.fetchall(sql)
        assert [str(r["kind"]) for r in journal][:3] == [
            "SET_MARGIN_TYPE",
            "MARKET_OPEN",
            "PLACE_STOP",
        ]
        assert all(str(r["status"]) == "CONFIRMED" for r in journal)

        await _recompute(coordinator, projector, "copyc1", {"BTCUSDT"}, snapshot_scope={"BTCUSDT"})
        assert len(await db.fetchall(sql)) == len(journal)
        assert follower_qty(fake, "copyc1") == D("0.019")

    async def test_isolated_margin_shortfall_flattens_after_authoritative_post_fill_check(
        self, env, monkeypatch
    ) -> None:
        projector, _c, fake, db, _d, _f = env
        fake.margin_types[("main", "BTCUSDT")] = "ISOLATED"
        orig_risk = fake.position_risk

        async def underfunded(aid: str, symbol: str | None = None):
            rows = await orig_risk(aid, symbol)
            if aid == "copyc1":
                for row in rows:
                    if row.symbol == "BTCUSDT" and row.position_amt != 0:
                        row.isolated_margin = D(0)
            return rows

        monkeypatch.setattr(fake, "position_risk", underfunded)
        await open_master_long(projector, fake)
        assert follower_qty(fake, "copyc1") == 0 and follower_stop(fake, "copyc1") is None
        close = await db.fetchone(
            "SELECT status FROM execution_commands WHERE account_id='copyc1' "
            "AND kind='MARKET_CLOSE' ORDER BY rowid DESC LIMIT 1"
        )
        assert close is not None and close["status"] == "CONFIRMED"


class TestReduceAndStops:
    async def test_master_partial_reduce_scales_followers(self, env) -> None:
        projector, _c, fake, _db, _d, fids = env
        await open_master_long(projector, fake)
        await projector.apply_raw(_fill(1200, "0.3", "SELL", ap="65200"))
        for fid in fids:
            assert follower_qty(fake, fid) == D("0.013"), fid

    async def test_stop_farther_reduces_qty(self, env) -> None:
        projector, _c, fake, _db, _d, _f = env
        await open_master_long(projector, fake)
        qty_before = follower_qty(fake, "copyc1")
        await projector.apply_raw(stop_new(E=1300, c="m-stop-2", sp="64000", i=102))
        await projector.apply_raw(_cancel_stop(1301, "m-stop", "64500"))
        qty_after = follower_qty(fake, "copyc1")
        assert qty_after < qty_before and qty_after == D("0.009")
        stop = follower_stop(fake, "copyc1")
        assert stop is not None and stop.stop_price == D("64000")

    async def test_stop_closer_keeps_qty(self, env) -> None:
        projector, _c, fake, _db, _d, _f = env
        await open_master_long(projector, fake)
        qty_before = follower_qty(fake, "copyc1")
        await projector.apply_raw(stop_new(E=1400, c="m-stop-3", sp="64900", i=103))
        await projector.apply_raw(_cancel_stop(1401, "m-stop", "64500"))
        assert follower_qty(fake, "copyc1") == qty_before


class TestFailureIsolation:
    async def test_margin_error_isolates_follower_and_degrades(self, env) -> None:
        projector, _c, fake, db, _d, fids = env
        fake.fail_next["copyc3"] = "-2019"
        await open_master_long(projector, fake)
        for fid in fids:
            assert follower_qty(fake, fid) == (D(0) if fid == "copyc3" else D("0.019")), fid
        flag = await SettingsRepo(db).get_flag("degraded")
        assert flag is not None and "copyc3" in flag
        row = await db.fetchone(
            "SELECT status, last_error FROM execution_commands WHERE account_id='copyc3' "
            "AND status='FAILED'"
        )
        assert row is not None and "-2019" in row["last_error"]

    async def test_503_retries_and_succeeds(self, env) -> None:
        projector, _c, fake, _db, _d, _f = env
        fake.fail_next["copyc2"] = "503"
        await open_master_long(projector, fake)
        assert follower_qty(fake, "copyc2") == D("0.019")
        assert any(c.endswith("r2") for a, c in fake.placed_log if a == "copyc2")

    async def test_accepted_market_open_response_lost_has_one_economic_fill(self, env) -> None:
        projector, _c, fake, _db, _d, _f = env
        fake.fail_next["copyc2"] = "503-after-fill"
        await open_master_long(projector, fake)
        fills = [
            o for k, o in fake.orders.items() if k.startswith("copyc2|") and o.type == "MARKET"
        ]
        assert len(fills) == 1 and fills[0].executed_qty == D("0.019")
        assert follower_qty(fake, "copyc2") == D("0.019")

    async def test_accepted_market_close_response_lost_has_one_economic_fill(self, env) -> None:
        projector, _c, fake, _db, _d, _f = env
        await open_master_long(projector, fake)

        def _mkts() -> int:
            return sum(
                1 for k, o in fake.orders.items() if k.startswith("copyc2|") and o.type == "MARKET"
            )

        before = _mkts()
        fake.fail_next["copyc2"] = "503-after-fill"
        await projector.apply_raw(_fill(1200, "1", "SELL", ap="65500", rp="5"))
        assert _mkts() == before + 1 and follower_qty(fake, "copyc2") == 0


class TestEconomicOutcomeRecovery:
    async def test_partial_response_lost_next_plan_contains_only_residual(
        self, db: Database
    ) -> None:
        fake = FakeAster(fill_price=D("65000"))
        fake.add_account("copyc1", D("1000"))
        executor = Executor(
            lambda _aid: fake, CommandRepo(db), OrderLinkRepo(db), {}, settings=SettingsRepo(db)
        )
        payload = {
            "symbol": "BTCUSDT",
            "side": "BUY",
            "type": "MARKET",
            "quantity": "0.05",
            "newOrderRespType": "RESULT",
        }
        first_action = ExecutionAction(
            ActionKind.MARKET_OPEN, "BTCUSDT", payload, "planner-open", None, 1
        )
        fake.partial_market_fill_ratio, fake.fail_next["copyc1"] = D("0.4"), "503-after-fill"

        first = await executor.submit(ExecutionPlan("copyc1", None, [first_action]))
        assert first[0].status == "CONFIRMED" and follower_qty(fake, "copyc1") == D("0.02")

        key = PositionKey("BTCUSDT")
        actual = AccountState(
            "copyc1",
            D("1000"),
            {key: PositionState(key, D("0.02"), D("65000"), 20, D("65000"), D("100"))},
        )
        residual_plan = build_plan(
            actual,
            TargetState("copyc1", [TargetPosition(key, D("0.05"), None, None, 20)]),
            {"BTCUSDT": btc_filters()},
            lambda kind, symbol, seq: f"residual-{kind.value}-{symbol}-{seq}",
        )
        mkts = [a for a in residual_plan.actions if a.kind == ActionKind.MARKET_OPEN]
        assert len(mkts) == 1 and mkts[0].payload["quantity"] == "0.03"

        fake.partial_market_fill_ratio = None
        second = await executor.submit(residual_plan)
        assert second[0].status == "CONFIRMED" and follower_qty(fake, "copyc1") == D("0.05")
        assert [o.executed_qty for o in fake.orders.values() if o.type == "MARKET"] == [
            D("0.02"),
            D("0.03"),
        ]


class TestProtectionQuantitySafety:
    async def test_fixed_stop_grow_same_level_then_trigger_flattens(self, env) -> None:
        _p, coordinator, fake, _db, _d, _f = env
        fid, key = "copyc1", PositionKey("BTCUSDT")
        fake.positions[(fid, "BTCUSDT:BOTH")] = D("0.02")
        fake.entry_prices[(fid, "BTCUSDT:BOTH")] = D("65000")
        fake.orders[f"{fid}|ct-old-fixed"] = _mk_order("STOP", "ct-old-fixed")
        actual = await coordinator._snapshot(_fr(coordinator, fid))
        target = TargetPosition(key, D("0.05"), D("64500"), None, 20, stop_type="STOP")
        plan = build_plan(
            actual,
            TargetState(fid, [target]),
            {"BTCUSDT": btc_filters()},
            coordinator._coid_factory(),
        )
        assert [a.kind.value for a in plan.actions] == [
            "MARKET_OPEN",
            "PLACE_STOP",
            "CANCEL_ORDER",
        ]
        await coordinator._executor.submit(plan)
        new_stop = next(
            o
            for o in fake.orders.values()
            if o.client_order_id != "ct-old-fixed" and o.status == "NEW"
        )
        assert new_stop.orig_qty == D("0.05")
        fake.set_price(D("64400"))
        assert follower_qty(fake, fid) == 0

    async def test_partial_market_fill_is_protected_at_live_remainder(self, env) -> None:
        projector, _c, fake, _db, _d, fids = env
        fake.partial_market_fill_ratio = D("0.5")
        try:
            await open_master_long(projector, fake)
            for fid in fids:
                stop = follower_stop(fake, fid)
                assert D(0) < follower_qty(fake, fid) < D("0.019")
                assert stop is not None and stop.close_position
        finally:
            fake.partial_market_fill_ratio = None

    async def test_grow_is_flattened_when_replacement_stop_fails_twice(self, env) -> None:
        _p, coordinator, fake, db, _d, _f = env
        fid, key = "copyc1", PositionKey("BTCUSDT")
        fake.positions[(fid, "BTCUSDT:BOTH")] = D("0.02")
        fake.entry_prices[(fid, "BTCUSDT:BOTH")] = D("65000")
        fake.orders[f"{fid}|ct-old-grow-fixed"] = _mk_order(
            "STOP", "ct-old-grow-fixed", price="64450", order_id=903
        )
        target = TargetPosition(key, D("0.05"), D("64500"), None, 20, stop_type="STOP")
        fr = _fr(coordinator, fid)
        plan = build_plan(
            await coordinator._snapshot(fr),
            TargetState(fid, [target]),
            {"BTCUSDT": btc_filters()},
            coordinator._coid_factory(),
        )
        fake.fail_order_types[(fid, "STOP")] = 2
        results = await coordinator._executor.submit(plan)
        assert results[0].status == "CONFIRMED" and follower_qty(fake, fid) == D("0.05")

        safety = await coordinator._post_execution_converge(
            fr, MasterState(), [target], plan, results
        )
        assert any(r.status == "FAILED" for r in [*results, *safety])
        assert follower_qty(fake, fid) == 0
        assert not any(
            o.status == "NEW" and o.type in {"STOP_MARKET", "STOP"} and c.startswith(f"{fid}|")
            for c, o in fake.orders.items()
        )
        degraded = await SettingsRepo(db).get_flag("degraded")
        assert degraded is not None and "unprotected-entry-flattened" in degraded

    async def test_entry_is_flattened_when_stop_fails_twice(self, env) -> None:
        projector, _c, fake, db, _d, _f = env
        fake.fail_order_types[("copyc1", "STOP_MARKET")] = 2
        await open_master_long(projector, fake)
        assert follower_qty(fake, "copyc1") == 0 and follower_stop(fake, "copyc1") is None
        degraded = await SettingsRepo(db).get_flag("degraded")
        assert degraded is not None and "unprotected-entry-flattened" in degraded

    async def test_manual_conditional_is_neither_selected_nor_canceled(self, env) -> None:
        _p, coordinator, fake, _db, _d, _f = env
        fid = "copyc1"
        fake.positions[(fid, "BTCUSDT:BOTH")] = D("0.02")
        fake.orders[f"{fid}|manual-stop"] = _mk_order(
            "STOP_MARKET", "manual-stop", qty="0", close_pos=True, reduce_only=False, order_id=902
        )
        actual = await coordinator._snapshot(_fr(coordinator, fid))
        assert actual.positions[PositionKey("BTCUSDT")].stop is None
        target = TargetPosition(PositionKey("BTCUSDT"), D("0.02"), D("64500"), None, 20)
        plan = build_plan(
            actual,
            TargetState(fid, [target]),
            {"BTCUSDT": btc_filters()},
            coordinator._coid_factory(),
        )
        assert all(a.payload.get("origClientOrderId") != "manual-stop" for a in plan.actions)


class TestRestartRecovery:
    async def test_boot_resolve_unknown_no_duplicates(self, env) -> None:
        _p, _c, fake, db, _d, _f = env
        coid = "ct-crash0000000000000001"
        fake.orders[f"copyc1|{coid}"] = _mk_order(
            "STOP_MARKET", coid, qty="0.019", order_id=999, side="SELL"
        )
        await db.execute(
            "INSERT INTO execution_commands(command_key, account_id, trade_id, kind, "
            "payload, priority, status, attempts, client_order_id, created_at, updated_at) "
            "VALUES ('k-crash', 'copyc1', NULL, 'PLACE_STOP', ?, 2, 'UNKNOWN', 1, ?, "
            "datetime('now'), datetime('now'))",
            ('{"symbol": "BTCUSDT"}', coid),
        )
        await db.conn.commit()
        report = await resolve_boot_unknowns(lambda _aid: fake, CommandRepo(db))
        assert report.confirmed == 1 and report.unresolved == 0
        assert ("copyc1", coid) not in fake.placed_log
        row = await db.fetchone("SELECT status FROM execution_commands WHERE command_key='k-crash'")
        assert row["status"] == "CONFIRMED"


class TestPauseAndWhitelist:
    async def test_pause_blocks_entries_close_passes(self, env) -> None:
        projector, _c, fake, db, _d, fids = env
        for fid in fids:
            await SettingsRepo(db).upsert_policy(
                RiskPolicy(D("0.01"), 20, D("0.01"), allow_new_entries=False), fid
            )
        await open_master_long(projector, fake)
        assert all(follower_qty(fake, fid) == 0 for fid in fids)
        fake.positions[("copyc1", "BTCUSDT:BOTH")] = D("0.019")
        await projector.apply_raw(_fill(1500, "1", "SELL"))
        assert follower_qty(fake, "copyc1") == 0

    async def test_non_whitelisted_symbol_ignored(self, env) -> None:
        projector, _c, fake, _db, _d, fids = env
        await projector.apply_raw(_fill(1600, "10", ap="150", s="SOLUSDT"))
        assert len(fake.placed_log) == 0 and all(follower_qty(fake, fid) == 0 for fid in fids)


class TestSelfStopGuard:
    async def test_upgrade_quarantines_pre_v61_protective_fill_when_query_fails(
        self, env, monkeypatch
    ) -> None:
        projector, coordinator, fake, db, _d, _f = env
        await open_master_long(projector, fake)
        fake.trigger_stop_fill("copyc2")
        fr = _fr(coordinator, "copyc2")
        await _recompute(coordinator, projector, "copyc2")
        obs = await SyncBasisRepo(db).get("copyc2", "BTCUSDT", "BOTH")
        assert obs is not None and obs["last_observed_qty"] == "0"
        assert obs["own_protective_filled"] == 1

        await db.execute_write(
            "UPDATE sync_basis SET own_protective_filled=0 "
            "WHERE account_id='copyc2' AND symbol='BTCUSDT' AND pos_side='BOTH'"
        )
        await db.execute_write(MIGRATIONS[62])
        q = await SyncBasisRepo(db).get("copyc2", "BTCUSDT", "BOTH")
        assert q is not None and q["external_close_reason"] == "UPGRADE_FLAT_CAUSE_UNKNOWN"
        actual = await coordinator.snapshot_follower(fr)
        policy = await SettingsRepo(db).get_policy("copyc2")
        assert policy is not None
        targets, skips = await coordinator.targets_for("copyc2", projector.state, actual, policy)
        assert any(t.key.symbol == "BTCUSDT" and t.qty == 0 for t in targets)
        assert any(s.reason is SkipReason.UPGRADE_FLAT_CAUSE_UNKNOWN for s in skips)

        async def unavailable(*_a: Any, **_kw: Any):
            raise TimeoutError("order history unavailable after upgrade")

        monkeypatch.setattr(fake, "query_order", unavailable)
        await _recompute(coordinator, projector, "copyc2")
        assert follower_qty(fake, "copyc2") == 0 and not resting_conditionals(fake, "copyc2")

        trade = await CopyTradeRepo(db).active_trade("BTCUSDT", "BOTH")
        assert trade is not None
        await CopyTradeRepo(db).close_trade(int(trade["trade_id"]))
        await CopyTradeRepo(db).open_trade("BTCUSDT", "BOTH", None)
        rearmed = await SyncBasisRepo(db).get("copyc2", "BTCUSDT", "BOTH")
        assert rearmed is not None and rearmed["external_close_blocked"] == 0
        assert rearmed["last_observed_qty"] is None

    async def test_follower_stop_fill_blocks_reentry_same_episode(self, env, monkeypatch) -> None:
        projector, coordinator, fake, db, _d, _f = env
        await open_master_long(projector, fake)
        fake.trigger_stop_fill("copyc2")
        assert follower_qty(fake, "copyc2") == 0

        await projector.apply_raw(stop_new(E=1700, c="m-stop-4", sp="64400", i=104))
        assert follower_qty(fake, "copyc2") == 0 and len(follower_qty_all(fake, "copyc2")) == 0
        row = await SyncBasisRepo(db).get("copyc2", "BTCUSDT", "BOTH")
        assert row is not None and int(row["external_close_blocked"]) == 0
        assert int(row["own_protective_filled"]) == 1

        async def unavailable(*_a: Any, **_kw: Any):
            raise TimeoutError("protective history unavailable")

        orig_query = fake.query_order
        monkeypatch.setattr(fake, "query_order", unavailable)
        fake.positions[("copyc2", "BTCUSDT:BOTH")] = D("0.005")
        fake.entry_prices[("copyc2", "BTCUSDT:BOTH")] = D("65000")
        await _recompute(coordinator, projector, "copyc2")
        assert follower_qty(fake, "copyc2") == 0
        monkeypatch.setattr(fake, "query_order", orig_query)

        await projector.apply_raw(_fill(1800, "1", "SELL"))
        await asyncio.sleep(0)
        assert await CopyTradeRepo(db).active_trade("BTCUSDT", "BOTH") is None
        await projector.apply_raw(_fill(1900, "1", i=200))
        await projector.apply_raw(stop_new(E=1905, c="m-stop-5", sp="64400", i=205))
        await asyncio.sleep(0)
        assert follower_qty(fake, "copyc2") == D("0.016")


class TestDuplicateProtectionConvergence:
    @staticmethod
    def _fail_next_cancel(fake: FakeAster, coid: str) -> None:
        original = fake.cancel_order

        async def flaky(aid, sym, *, orig_client_order_id=None, order_id=None):
            if orig_client_order_id == coid:
                raise AsterError(-1000, "simulated gateway loss", http_status=503)
            return await original(
                aid, sym, orig_client_order_id=orig_client_order_id, order_id=order_id
            )

        fake.cancel_order = flaky

    async def test_stale_stop_removed_after_failed_dependent_cancel(self, env) -> None:
        projector, coordinator, fake, db, _d, _f = env
        fid = "copyc1"
        await open_master_long(projector, fake)
        old_stop = follower_stop(fake, fid)
        assert old_stop is not None and old_stop.stop_price == D("64500")

        self._fail_next_cancel(fake, old_stop.client_order_id)
        try:
            await projector.apply_raw(stop_new(E=2000, c="m-stop-b", sp="64000", i=202))
        finally:
            del fake.cancel_order

        stops = [o for o in resting_conditionals(fake, fid) if o.type == "STOP_MARKET"]
        assert {o.stop_price for o in stops} == {D("64000"), D("64500")}

        await _recompute(coordinator, projector, fid)
        rem = [o for o in resting_conditionals(fake, fid) if o.type == "STOP_MARKET"]
        assert [o.stop_price for o in rem] == [D("64000")]
        assert rem[0].client_order_id != old_stop.client_order_id

        rows = await CommandRepo(db).recent(10_000)
        assert any(
            r["account_id"] == fid
            and r["kind"] == "CANCEL_ORDER"
            and r["status"] == "CONFIRMED"
            and json.loads(str(r["payload"]))["origClientOrderId"] == old_stop.client_order_id
            for r in rows
        ), "reconcile must have canceled the stale stop"

        before = len(rows)
        await _recompute(coordinator, projector, fid)
        assert len(await CommandRepo(db).recent(10_000)) == before

    async def test_stale_tp_removed_after_failed_dependent_cancel(self, env) -> None:
        projector, coordinator, fake, _db, _d, _f = env
        fid = "copyc1"
        await open_master_long(projector, fake)
        await projector.apply_raw(tp_new(E=2000, c="m-tp-a", sp="70000", i=203))
        old_tp = next(o for o in resting_conditionals(fake, fid) if o.type == "TAKE_PROFIT_MARKET")

        self._fail_next_cancel(fake, old_tp.client_order_id)
        try:
            await projector.apply_raw(tp_new(E=2100, c="m-tp-b", sp="70500", i=204))
        finally:
            del fake.cancel_order

        tps = [o for o in resting_conditionals(fake, fid) if o.type == "TAKE_PROFIT_MARKET"]
        assert {o.stop_price for o in tps} == {D("70000"), D("70500")}
        await _recompute(coordinator, projector, fid)
        tps = [o for o in resting_conditionals(fake, fid) if o.type == "TAKE_PROFIT_MARKET"]
        assert [o.stop_price for o in tps] == [D("70500")]

    async def test_flat_close_removes_picked_and_extra_protection_in_one_pass(self, env) -> None:
        projector, _c, fake, _db, _d, _f = env
        fid = "copyc1"
        await open_master_long(projector, fake)
        old_stop = follower_stop(fake, fid)
        assert old_stop is not None
        self._fail_next_cancel(fake, old_stop.client_order_id)
        try:
            await projector.apply_raw(stop_new(E=2000, c="m-stop-b", sp="64000", i=202))
        finally:
            del fake.cancel_order
        assert {o.stop_price for o in resting_conditionals(fake, fid)} == {D("64000"), D("64500")}
        await projector.apply_raw(_fill(2200, "1", "SELL"))
        assert follower_qty(fake, fid) == 0 and resting_conditionals(fake, fid) == []


class TestMasterFlipEpisodeSemantics:
    @staticmethod
    async def _wait_short(fake: FakeAster, fid: str) -> None:
        deadline = time.monotonic() + 10
        while follower_qty(fake, fid) >= 0 and time.monotonic() < deadline:
            await asyncio.sleep(0.05)

    async def test_flip_closes_long_opens_short_with_new_episode(self, env) -> None:
        projector, coordinator, fake, db, _d, _f = env
        fid = "copyc1"
        await open_master_long(projector, fake)
        assert follower_qty(fake, fid) == D("0.019")
        first = await CopyTradeRepo(db).active_trade("BTCUSDT", "BOTH")
        assert first is not None and int(first["direction"]) == 1

        await projector.apply_raw(_fill(1200, "1.5", "SELL"))
        await asyncio.sleep(0)
        assert follower_qty(fake, fid) == 0, "flip must close the old side"
        row = await SyncBasisRepo(db).get(fid, "BTCUSDT", "BOTH")
        assert row is None or int(row["zero_target"]) == 0, "flip zero must not latch"

        flipped = await CopyTradeRepo(db).active_trade("BTCUSDT", "BOTH")
        assert flipped is not None, "flip must leave an active episode"
        assert int(flipped["trade_id"]) != int(first["trade_id"]), "flip must open a NEW episode"
        assert int(flipped["direction"]) == -1, "new episode must carry the SHORT direction"

        await projector.apply_raw(stop_new(E=1210, c="m-stop-s", sp="65500", S="BUY"))
        await self._wait_short(fake, fid)
        qty = follower_qty(fake, fid)
        assert qty < 0, "follower must open the reversed side after a flip"
        stop = follower_stop(fake, fid)
        assert stop is not None and stop.stop_price == D("65500")
        for _ in range(2):
            await _recompute(coordinator, projector, fid)
        assert follower_qty(fake, fid) == qty

    async def test_flip_from_dust_flat_still_opens_short(self, env) -> None:
        projector, _c, fake, db, _d, _f = env
        fid = "copyc1"
        await open_master_long(projector, fake)
        assert follower_qty(fake, fid) == D("0.019")
        first = await CopyTradeRepo(db).active_trade("BTCUSDT", "BOTH")

        await projector.apply_raw(_fill(1200, "0.97", "SELL", q="1"))
        await asyncio.sleep(0)
        assert follower_qty(fake, fid) == 0
        row = await SyncBasisRepo(db).get(fid, "BTCUSDT", "BOTH")
        assert row is not None and int(row["zero_target"]) == 1, "dust flat must latch"

        await projector.apply_raw(_fill(1250, "0.05", "SELL", q="1"))
        await asyncio.sleep(0)
        flipped = await CopyTradeRepo(db).active_trade("BTCUSDT", "BOTH")
        assert flipped is not None and int(flipped["trade_id"]) != int(first["trade_id"])
        assert int(flipped["direction"]) == -1
        row = await SyncBasisRepo(db).get(fid, "BTCUSDT", "BOTH")
        assert row is None or int(row["zero_target"]) == 0, (
            "the flip's new episode must clear the sticky marker"
        )

        await projector.apply_raw(stop_new(E=1260, c="m-stop-s", sp="65500", S="BUY"))
        await self._wait_short(fake, fid)
        assert follower_qty(fake, fid) < 0, "SHORT entry must not be blocked by the old marker"


def _pop_pos(fake: FakeAster, fid: str = "copyc1") -> None:
    key = (fid, "BTCUSDT:BOTH")
    fake.positions.pop(key, None)
    fake.entry_prices.pop(key, None)


async def _basis(db: Database, fid: str = "copyc1"):
    return await SyncBasisRepo(db).get(fid, "BTCUSDT", "BOTH")


class TestDustReductionNoReentry:
    async def test_zero_rounded_target_stays_flat_until_new_episode(self, env) -> None:
        projector, coordinator, fake, db, _d, _f = env
        fid = "copyc1"
        await open_master_long(projector, fake)
        assert follower_qty(fake, fid) == D("0.019")

        await projector.apply_raw(_fill(1200, "0.97", "SELL", q="1"))
        await asyncio.sleep(0)
        assert follower_qty(fake, fid) == 0, "dust target must flatten the leg"
        dust_row = await _basis(db, fid)
        assert dust_row is not None and int(dust_row["external_close_blocked"]) == 0

        for _ in range(3):
            await _recompute(coordinator, projector, fid)
        assert follower_qty(fake, fid) == 0, "intentional flat must persist"

        await projector.apply_raw(stop_new(E=1300, c="m-stop-b", sp="64000", i=202))
        assert follower_qty(fake, fid) == 0

        await projector.apply_raw(_fill(1400, "0.03", "SELL", q="1"))
        assert follower_qty(fake, fid) == 0
        await projector.apply_raw(_fill(1500, "1", i=300))
        await projector.apply_raw(stop_new(E=1510, c="m-stop-c", sp="64500", i=302))
        assert follower_qty(fake, fid) > D("0"), "new episode must allow normal entry again"

    async def test_manual_close_blocks_reentry_until_new_episode_and_after_restart(
        self, env
    ) -> None:
        projector, coordinator, fake, db, _d, _f = env
        fid, key = "copyc1", ("copyc1", "BTCUSDT:BOTH")
        await open_master_long(projector, fake)
        assert follower_qty(fake, fid) > 0
        trade = await CopyTradeRepo(db).active_trade("BTCUSDT", "BOTH")
        assert trade is not None
        trade_id = int(trade["trade_id"])
        open_sql = (
            "SELECT COUNT(*) AS n FROM execution_commands "
            "WHERE account_id=? AND trade_id=? AND kind='MARKET_OPEN'"
        )
        before_opens = await db.fetchone(open_sql, (fid, trade_id))

        _pop_pos(fake, fid)
        await _recompute(coordinator, projector, fid)
        assert follower_qty(fake, fid) == 0
        assert resting_conditionals(fake, fid) == [], "orphan bot protection must be canceled"
        row = await _basis(db, fid)
        assert row is not None and int(row["episode_trade_id"]) == trade_id
        assert int(row["external_close_blocked"]) == 1
        assert row["external_close_reason"] == "EXTERNAL_OR_UNKNOWN"

        fake.positions[key], fake.entry_prices[key] = D("0.005"), D("65000")
        await _recompute(coordinator, projector, fid)
        assert follower_qty(fake, fid) == 0 and resting_conditionals(fake, fid) == []

        for changed in ({"*"}, {"ETHUSDT"}, {"*"}):
            await _recompute(coordinator, projector, fid, changed)
        assert int((await db.fetchone(open_sql, (fid, trade_id)))["n"]) == int(before_opens["n"])
        assert follower_qty(fake, fid) == 0

        _, restarted = build_e2e_stack(db, fake, [fid], symbols=["BTCUSDT", "ETHUSDT"])
        await _recompute(restarted, projector, fid)
        assert follower_qty(fake, fid) == 0

        await projector.apply_raw(_fill(1400, "1", "SELL"))
        await projector.apply_raw(_fill(1500, "1", i=300))
        await projector.apply_raw(stop_new(E=1510, c="m-stop-new", sp="64500", i=302))
        new_trade = await CopyTradeRepo(db).active_trade("BTCUSDT", "BOTH")
        assert new_trade is not None and int(new_trade["trade_id"]) != trade_id
        assert follower_qty(fake, fid) > 0

    async def test_incomplete_follower_read_does_not_create_external_close_marker(
        self, env, monkeypatch
    ) -> None:
        projector, coordinator, fake, db, _d, _f = env
        fid = "copyc1"
        await open_master_long(projector, fake)
        assert follower_qty(fake, fid) > 0
        _pop_pos(fake, fid)
        orig_risk = fake.position_risk

        async def unavailable(*_a: Any, **_kw: Any):
            raise TimeoutError("synthetic authoritative read failure")

        monkeypatch.setattr(fake, "position_risk", unavailable)
        with pytest.raises(TimeoutError, match="authoritative read failure"):
            await _recompute(coordinator, projector, fid)
        failed = await _basis(db, fid)
        assert failed is not None and int(failed["external_close_blocked"]) == 0

        monkeypatch.setattr(fake, "position_risk", orig_risk)
        await _recompute(coordinator, projector, fid)
        rec = await _basis(db, fid)
        assert rec is not None and int(rec["external_close_blocked"]) == 1
        assert follower_qty(fake, fid) == 0

    async def test_new_partial_engine_close_cursor_does_not_explain_full_external_flat(
        self, env
    ) -> None:
        projector, coordinator, fake, db, _d, _f = env
        fid = "copyc1"
        await open_master_long(projector, fake)
        assert follower_qty(fake, fid) > D("0.001")
        trade = await CopyTradeRepo(db).active_trade("BTCUSDT", "BOTH")
        assert trade is not None
        commands = CommandRepo(db)
        await commands.insert(
            "synthetic-partial-close",
            fid,
            int(trade["trade_id"]),
            "MARKET_CLOSE",
            '{"quantity":"0.001","reduceOnly":"true","symbol":"BTCUSDT"}',
            1,
            "ct-synthetic-partial",
        )
        await commands.set_status("synthetic-partial-close", "CONFIRMED")
        _pop_pos(fake, fid)
        await _recompute(coordinator, projector, fid)
        row = await _basis(db, fid)
        assert row is not None and int(row["external_close_blocked"]) == 1
        assert follower_qty(fake, fid) == 0

    @pytest.mark.parametrize("executed", [D("0"), D("0.001")])
    async def test_requested_full_close_does_not_hide_external_flat_when_fill_short(
        self, env, executed: D
    ) -> None:
        projector, coordinator, fake, db, _d, _f = env
        fid = "copyc1"
        await open_master_long(projector, fake)
        held = follower_qty(fake, fid)
        trade = await CopyTradeRepo(db).active_trade("BTCUSDT", "BOTH")
        assert trade is not None
        commands = CommandRepo(db)
        await commands.insert(
            "synthetic-full-request-short-fill",
            fid,
            int(trade["trade_id"]),
            "MARKET_CLOSE",
            json.dumps({"quantity": format(held, "f"), "symbol": "BTCUSDT"}),
            1,
            "ct-short-fill",
        )
        await commands.set_status(
            "synthetic-full-request-short-fill", "CONFIRMED", executed_qty=executed
        )
        _pop_pos(fake, fid)
        await _recompute(coordinator, projector, fid)
        row = await _basis(db, fid)
        assert row is not None and int(row["external_close_blocked"]) == 1
