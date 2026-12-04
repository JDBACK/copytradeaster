"""Cross-component regressions from the independent pre-mainnet review."""

from __future__ import annotations

import asyncio
import json
import time
from dataclasses import replace
from decimal import Decimal as D
from types import SimpleNamespace

import pytest

from copytradeaster.app import App
from copytradeaster.aster.trading_api import AsterError, PlaceOrderRequest
from copytradeaster.domain.models import (
    AccountState,
    ActionKind,
    ExecutionAction,
    PositionKey,
    PositionState,
    PosSide,
    Side,
    TargetPosition,
    TargetState,
)
from copytradeaster.master.projector import MasterState
from copytradeaster.risk.account_budget import reserve_account_budget
from copytradeaster.trading.coordinator import FollowerRuntime
from copytradeaster.trading.executor import command_key_of
from copytradeaster.trading.planner import build_plan
from copytradeaster.trading.reconciler import ReconcileReport
from copytradeaster.trading.registry import FollowerRegistry
from tests.testnet.test_pre_mainnet_load_live import _submit_master_order
from tests.unit.trading._helpers import (
    FakeLevClient,
    SimpleMarketPosition,
    SimplePosition,
    build_coordinator_env,
    build_journal_env,
    build_recon_env,
    delta_of,
    filters_provider,
    leverage_action,
    make_lev_manager,
    master_state,
    open_action,
    plan_of,
    stop_action,
)


@pytest.fixture
async def journal_env(db):
    return await build_journal_env(db)


@pytest.fixture
async def recon_env(db):
    return await build_recon_env(db)


@pytest.fixture
async def coordinator_env(db):
    return await build_coordinator_env(db)


def _pos(key, qty="1", *, entry="100", mark="100", liq="0"):
    return PositionState(key, D(qty), D(entry), 20, D(mark), D(liq))


def _tgt(key, qty="1", *, stop="90", lev=20):
    return TargetPosition(key, D(qty), D(stop), None, lev)


def _probe_open(coid: str):
    return ExecutionAction(ActionKind.MARKET_OPEN, "BTCUSDT", {"symbol": "BTCUSDT"}, coid, None, 1)


async def test_changed_target_cannot_bypass_unknown_and_other_account_can_trade(journal_env):
    ex, client, cmds, _, _ = journal_env
    old = plan_of(open_action())
    key = command_key_of(old, old.actions[0])
    await cmds.insert(
        key, old.account_id, None, "MARKET_OPEN", json.dumps(old.actions[0].payload), 1, "ct-old"
    )
    await cmds.set_status(key, "UNKNOWN")
    assert (await ex.submit(plan_of(open_action(qty="0.06"))))[
        0
    ].status == "BLOCKED" and client.place_calls == 0
    eth = replace(
        open_action(), symbol="ETHUSDT", payload={**open_action().payload, "symbol": "ETHUSDT"}
    )
    assert (await ex.submit(plan_of(eth)))[0].status == "BLOCKED"
    assert (await ex.submit(replace(plan_of(open_action()), account_id="copyc2")))[
        0
    ].status == "CONFIRMED"
    assert client.place_calls == 1
    await ex.submit(plan_of(stop_action()))
    assert client.place_calls == 2


async def test_confirmed_leverage_requires_current_exchange_proof(journal_env):
    ex, client, _, _, _ = journal_env
    plan = plan_of(leverage_action())
    assert (await ex.submit(plan))[0].status == "CONFIRMED"
    client.positions_result = [SimplePosition(200)]
    assert (await ex.submit(plan))[0].status == "CONFIRMED"
    assert client.leverage_calls == [("BTCUSDT", 20), ("BTCUSDT", 20)]
    client.positions_result = [SimplePosition(20)]
    await ex.submit(plan)
    assert len(client.leverage_calls) == 2


async def test_hedge_has_one_shared_leverage_dependency(journal_env):
    ex, client, _, _, _ = journal_env
    keys = [PositionKey("BTCUSDT", side) for side in (PosSide.LONG, PosSide.SHORT)]
    actual = AccountState("copyc1", D(1000), {}, symbol_leverages={"BTCUSDT": 200})
    targets = [
        _tgt(keys[0], "0.01", stop="64000", lev=28),
        _tgt(keys[1], "-0.01", stop="66000", lev=50),
    ]
    plan = build_plan(
        actual, TargetState("copyc1", targets), filters_provider(), lambda _k, _s, n: f"ct-{n}"
    )
    sets = [a for a in plan.actions if a.kind == ActionKind.SET_LEVERAGE]
    assert len(sets) == 1 and sets[0].payload["leverage"] == "28"

    async def rejected(*_args):
        raise AsterError(-4028, "rejected")

    client.set_leverage = rejected
    res = await ex.submit(plan)
    assert (
        res[0].status == "FAILED"
        and all(r.status == "BLOCKED" for r in res[1:])
        and client.place_calls == 0
    )


async def test_registry_concurrent_last_slot_and_shadow_exclusion():
    reg = FollowerRegistry(max_real_followers=1)
    outs = await asyncio.gather(
        *(reg.publish_new(FollowerRuntime(aid, object(), None)) for aid in ("a", "b")),
        return_exceptions=True,
    )
    assert sum(isinstance(r, ValueError) for r in outs) == 1 and len(reg) == 1
    await reg.publish_new(FollowerRuntime("shadow", object(), None, execution_mode="SHADOW"))
    assert len(reg) == 2


async def test_liquidation_between_entry_and_current_mark_is_not_discarded(recon_env):
    coord = recon_env[0]._coordinator
    long_p = _pos(PositionKey("BTCUSDT", PosSide.LONG), entry="80000", mark="82000", liq="81700")
    short_p = _pos(
        PositionKey("BTCUSDT", PosSide.SHORT), "-1", entry="82000", mark="80000", liq="80300"
    )
    assert coord._liquidation_violated(long_p, D(81500)) and coord._liquidation_violated(
        short_p, D(80500)
    )
    long_p.liquidation_price = D("25500000")
    assert not coord._liquidation_violated(long_p, D(81500))


async def test_reconcile_uses_call_result_without_bounded_journal_scan(recon_env):
    reconciler, fr, _ = recon_env

    async def forbidden(*_args):
        raise AssertionError("journal counts cannot prove convergence")

    reconciler._coordinator.commands.recent = forbidden
    assert (await reconciler.reconcile(MasterState(D(1000), {}))).per_account == {fr.account_id: 0}


async def test_parallel_reconcile_scopes_are_isolated(recon_env):
    reconciler, _, _ = recon_env
    coord, seen, entered, release = reconciler._coordinator, [], asyncio.Event(), asyncio.Event()

    async def recompute(*_args, **_kw):
        scope = coord._snapshot_scope.get()
        seen.append(scope)
        if scope == {"BTCUSDT"}:
            entered.set()
            await release.wait()
            assert coord._snapshot_scope.get() == {"BTCUSDT"}
        return 0

    coord._recompute_follower = recompute
    first = asyncio.create_task(
        reconciler.reconcile(MasterState(D(0), {}), snapshot_scope={"BTCUSDT"})
    )
    await asyncio.wait_for(entered.wait(), 1)
    await reconciler.reconcile(MasterState(D(0), {}), snapshot_scope={"ETHUSDT"})
    release.set()
    await asyncio.wait_for(first, 1)
    assert seen == [{"BTCUSDT"}, {"ETHUSDT"}] and coord._snapshot_scope.get() is None


@pytest.mark.parametrize("sides", [(PosSide.BOTH, PosSide.BOTH), (PosSide.LONG, PosSide.SHORT)])
def test_account_budget_sums_symbols_and_hedge_legs(sides):
    keys = [
        PositionKey("BTCUSDT", sides[0]),
        PositionKey("ETHUSDT" if sides[0] == PosSide.BOTH else "BTCUSDT", sides[1]),
    ]
    flts = {
        s: replace(f, min_notional=D(0), min_qty=D("0.001")) for s, f in filters_provider().items()
    }
    actual = AccountState("a", D(1000), {}, equity_usdt=D(1000))
    targets = [_tgt(keys[0], "10"), _tgt(keys[1], "-10", stop="110")]
    bounded = reserve_account_budget(
        actual,
        targets,
        {k: _pos(k) for k in keys},
        flts,
        max_total_risk_pct=D("0.1"),
        fee_buffer_pct=D("0.001"),
    )
    assert (
        sum(abs(t.qty) * D("10.1") for t in bounded) <= D(100)
        and sum(abs(t.qty) for t in bounded) > 0
    )


def test_pending_close_and_missing_stop_do_not_release_budget():
    btc, eth = PositionKey("BTCUSDT"), PositionKey("ETHUSDT")
    actual = AccountState("a", D(1000), {btc: _pos(btc)}, equity_usdt=D(1000))
    bounded = reserve_account_budget(
        actual,
        [_tgt(btc, "0"), _tgt(eth)],
        {eth: _pos(eth)},
        filters_provider(),
        max_total_risk_pct=D("0.1"),
        fee_buffer_pct=D("0.001"),
    )
    assert [t.qty for t in bounded] == [D(0), D(0)]


async def test_worker_observes_lower_leverage_after_shared_mutation_barrier(journal_env):
    ex = journal_env[0]
    client = FakeLevClient(risk_leverages=[200])
    clients = {"main": FakeLevClient(), "copyc1": client}
    mgr = make_lev_manager(clients, symbols=["BTCUSDT"], mutation_context=ex.mutation_context)
    await mgr.refresh_catalog()
    async with ex.mutation_context("copyc1"):
        task = asyncio.create_task(mgr.prepare_symbol("copyc1", "BTCUSDT"))
        await asyncio.sleep(0)
        assert not task.done()
        client.risk_leverages = [44]
    assert (
        await asyncio.wait_for(task, 1) == 44
        and mgr.is_ready("copyc1", "BTCUSDT")
        and client.set_calls == []
    )
    restarted = make_lev_manager(clients, symbols=["BTCUSDT"])
    await restarted.refresh_catalog()
    assert await restarted.prepare_symbol("copyc1", "BTCUSDT") == 44 and client.set_calls == []


async def test_stale_leverage_confirmation_with_empty_reads_reprovisions(journal_env):
    ex, client, cmds, _, _ = journal_env
    plan = plan_of(leverage_action())
    first = (await ex.submit(plan))[0]
    assert first.status == "CONFIRMED"
    client.positions_result = []
    assert (await ex.submit(plan))[0].status == "CONFIRMED" and len(client.leverage_calls) == 2
    assert (await cmds.get(first.command_key))["status"] == "CONFIRMED"
    assert (await ex.submit(plan_of(open_action())))[
        0
    ].status == "CONFIRMED" and client.place_calls == 1


def test_account_margin_is_reserved_once_for_all_increments():
    keys = [PositionKey("BTCUSDT"), PositionKey("ETHUSDT")]
    actual = AccountState("a", D(100), {}, equity_usdt=D(10000))
    bounded = reserve_account_budget(
        actual,
        [_tgt(k, "10", lev=2) for k in keys],
        {k: _pos(k) for k in keys},
        filters_provider(),
        max_total_risk_pct=D("0.1"),
        fee_buffer_pct=D("0.001"),
    )
    assert (
        sum(abs(t.qty) * D(100) / 2 for t in bounded) <= D(80)
        and sum(abs(t.qty) for t in bounded) > 0
    )


async def test_health_requires_authoritative_current_proof_not_historical_failures(journal_env):
    cmds = journal_env[2]
    app = App.__new__(App)
    app.commands, app._ready = cmds, True
    app.projector = SimpleNamespace(dirty_symbols=set())
    app.follower_registry = FollowerRegistry()
    app.cfg = SimpleNamespace(max_followers=10, symbol_whitelist=[])
    app.leverage = SimpleNamespace(pending_count=lambda: 0)
    act = open_action()
    await cmds.insert(
        "historical", "gone", None, act.kind.value, json.dumps(act.payload), 1, "ct-past"
    )
    await cmds.set_status("historical", "FAILED")
    assert await app._sweep_hold_reason(ReconcileReport()) is None
    assert await app._sweep_hold_reason(ReconcileReport(authoritative=False)) == "scoped-snapshot"
    assert (await app._sweep_hold_reason(ReconcileReport(per_account={"a": 1}))).startswith(
        "unconverged:"
    )
    await cmds.set_status("historical", "UNKNOWN")
    assert (await app._sweep_hold_reason(ReconcileReport())).startswith("in-flight:")


async def test_load_harness_does_not_retry_from_partial_position_progress(journal_env, monkeypatch):
    client = journal_env[1]
    client.history_error = AsterError(-1006, "history unavailable")

    async def partial(*_args):
        client.place_calls += 1
        client.positions_result = [SimpleMarketPosition("0.001")]
        raise AsterError(-1000, "lost response", http_status=503)

    client.place_order = partial
    monkeypatch.setattr("copytradeaster.trading.executor.RECOVERY_QUERY_BACKOFF_S", 0)
    stats = dict.fromkeys(
        ("unknown_outcomes", "retries", "resolved_by_position", "resolved_by_query"), 0
    )
    req = PlaceOrderRequest(
        "BTCUSDT", Side.BUY, "MARKET", quantity=D("0.002"), new_client_order_id="ct-unit"
    )
    with pytest.raises(RuntimeError, match="master outcome unresolved"):
        await _submit_master_order(client, req, stats)
    assert client.place_calls == 1 and stats["retries"] == 0


def _seed_btc(fr) -> None:
    fr.client.positions[PositionKey("BTCUSDT")] = {
        "qty": D("0.01"),
        "stop": D("64500"),
        "leverage": 20,
    }


def _no_sell_market(fr) -> bool:
    return not any(p["type"] == "MARKET" and p["side"] == "SELL" for p in fr.client.placed)


async def test_fresh_authoritative_reconcile_supersedes_old_postfill_state(coordinator_env):
    coord, followers, _, _ = coordinator_env
    await coord.on_master_delta(delta_of(master_state(qty=D(0), stop=None)))
    fr = followers[0]
    _seed_btc(fr)
    await coord.recompute_follower(fr, delta_of(master_state()))
    assert _no_sell_market(fr)
    fr.client.placed.clear()
    assert time.monotonic() - coord._last_master_state_at < 10
    await coord.on_command_confirmed(fr.account_id, _probe_open("probe"))
    await coord.drain_postfill_tasks(timeout_s=5)
    assert _no_sell_market(fr)


async def test_postfill_uses_newer_delta_arriving_during_lock_wait(coordinator_env):
    coord, followers, _, _ = coordinator_env
    fr = followers[0]
    await coord.on_master_delta(delta_of(master_state(qty=D(0), stop=None)))
    _seed_btc(fr)
    async with coord._executor.mutation_context(fr.account_id):
        await coord.on_command_confirmed(fr.account_id, _probe_open("probe-race"))
        assert len(coord._postfill_tasks) == 1
        await coord.recompute_follower(followers[1], delta_of(master_state()))
        fr.client.placed.clear()
    await coord.drain_postfill_tasks(timeout_s=5)
    assert _no_sell_market(fr)


async def _run_locked_postfill_race(
    coord, followers, initial_master, updated_master, coid, on_mid=None
):
    fr = followers[0]
    await coord.on_master_delta(delta_of(initial_master))
    _seed_btc(fr)
    entered, orig = asyncio.Event(), coord._recompute_follower

    async def observe(runtime, delta, **kw):
        if runtime is fr:
            entered.set()
        return await orig(runtime, delta, **kw)

    coord._recompute_follower = observe
    async with fr.lock:
        await coord.on_command_confirmed(fr.account_id, _probe_open(coid))
        await asyncio.wait_for(entered.wait(), timeout=2)
        await coord.recompute_follower(followers[1], delta_of(updated_master))
        assert coord._last_master_state is updated_master
        if on_mid is not None:
            on_mid()
        fr.client.placed.clear()
    await coord.drain_postfill_tasks(timeout_s=5)
    assert _no_sell_market(fr)


async def test_postfill_refresh_while_waiting_for_follower_lock(coordinator_env):
    coord, followers, _, _ = coordinator_env
    await _run_locked_postfill_race(
        coord, followers, master_state(qty=D(0), stop=None), master_state(), "remaining-race"
    )


async def test_postfill_rechecks_ttl_for_latest_state_after_follower_lock(
    coordinator_env, monkeypatch
):
    coord, followers, _, _ = coordinator_env
    await _run_locked_postfill_race(
        coord,
        followers,
        master_state(),
        master_state(qty=D(0), stop=None),
        "latest-ttl",
        on_mid=lambda: monkeypatch.setattr(
            "copytradeaster.trading.coordinator.POSTFILL_STATE_MAX_AGE_S", 0
        ),
    )
