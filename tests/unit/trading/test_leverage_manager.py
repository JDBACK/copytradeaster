"""LeverageManager control-plane unit tests against fake clients."""

from __future__ import annotations

import asyncio

import pytest

from copytradeaster.aster.trading_api import AsterError
from copytradeaster.trading.leverage import LeverageError, PrepareReport
from tests.unit.trading._helpers import FakeLevClient, make_lev_manager


async def _setup(c1=None, *, main=None, refresh=True, syms=None, **kw):
    clients = {"main": main or FakeLevClient(), "copyc1": c1 or FakeLevClient()}
    mgr = make_lev_manager(clients, symbols=syms or ["BTCUSDT"], **kw)
    if refresh:
        await mgr.refresh_catalog(["BTCUSDT"] if syms is None else syms)
    return mgr, clients


async def test_prepare_reuses_authoritative_configuration_without_write():
    mgr, clients = await _setup(syms=["BTCUSDT", "ETHUSDT"])
    assert await mgr.prepare_symbol("copyc1", "BTCUSDT") == 200
    assert clients["copyc1"].set_calls == [] and clients["copyc1"].bracket_calls == []
    assert mgr.is_ready("copyc1", "BTCUSDT") and mgr.confirmed("copyc1", "BTCUSDT") == 200


async def test_rejected_post_falls_back_to_account_bracket_and_lower_post():
    charlie = FakeLevClient(account_max=100, reject_first_post=True, risk_leverages=[250])
    mgr = make_lev_manager(
        {"main": FakeLevClient(account_max=200), "charlie": charlie}, symbols=["BTCUSDT"]
    )
    await mgr.refresh_catalog()
    assert await mgr.prepare_symbol("charlie", "BTCUSDT") == 100
    assert charlie.bracket_calls == [("charlie", "BTCUSDT")]
    assert charlie.set_calls[-1] == ("charlie", "BTCUSDT", 100)
    assert mgr.is_ready("charlie", "BTCUSDT")


async def test_concurrent_prepare_same_key_sends_single_network_sequence():
    mgr, clients = await _setup(operator_max_leverage=100)
    orig, gate = clients["copyc1"].set_leverage, asyncio.Event()

    async def slow_set(aid, sym, lev):
        await gate.wait()
        await orig(aid, sym, lev)

    clients["copyc1"].set_leverage = slow_set
    task = asyncio.gather(*(mgr.prepare_symbol("copyc1", "BTCUSDT") for _ in range(5)))
    await asyncio.sleep(0.05)
    gate.set()
    assert await asyncio.wait_for(task, timeout=5) == [100] * 5
    assert clients["copyc1"].set_calls == [("copyc1", "BTCUSDT", 100)]


async def test_catalog_downshift_invalidates_readiness_until_reprepared():
    mgr, clients = await _setup()
    await mgr.prepare_symbol("copyc1", "BTCUSDT")
    assert mgr.is_ready("copyc1", "BTCUSDT")
    clients["main"].account_max = 100
    await mgr.refresh_catalog()
    assert not mgr.is_ready("copyc1", "BTCUSDT")
    assert await mgr.prepare_symbol("copyc1", "BTCUSDT") == 100
    assert clients["copyc1"].set_calls == [("copyc1", "BTCUSDT", 100)]
    assert mgr.is_ready("copyc1", "BTCUSDT")


async def test_failed_prepare_invalidates_and_reports_safe_category():
    mgr, clients = await _setup(operator_max_leverage=100)

    async def always_fail(_aid, _sym, _lev):
        raise AsterError(-2019, "margin insufficient")

    clients["copyc1"].set_leverage = always_fail
    rep = await mgr.prepare_account("copyc1", ["BTCUSDT"])
    assert isinstance(rep, PrepareReport) and rep.confirmed == {}
    assert rep.failed == {"BTCUSDT": "aster:-2019"}
    assert not mgr.is_ready("copyc1", "BTCUSDT") and mgr.confirmed("copyc1", "BTCUSDT") is None


async def test_observe_restores_confirmed_state_after_restart_without_writes():
    mgr, clients = await _setup()
    mgr.observe("copyc1", {"BTCUSDT": 200})
    assert mgr.is_ready("copyc1", "BTCUSDT") and mgr.confirmed("copyc1", "BTCUSDT") == 200
    assert clients["copyc1"].set_calls == []


async def test_unavailable_bracket_seeds_unanimous_live_configuration():
    clients = {
        "main": FakeLevClient(bracket_error=True),
        "copyc1": FakeLevClient(timeout_first_post=True, risk_leverages=[200]),
        "copyc2": FakeLevClient(risk_leverages=[200]),
    }
    mgr = make_lev_manager(clients, symbols=["BTCUSDT"], accounts=lambda: ["copyc1", "copyc2"])
    mgr.observe("copyc1", {"BTCUSDT": 200})
    mgr.observe("copyc2", {"BTCUSDT": 200})
    await mgr.refresh_catalog(["BTCUSDT"])
    assert mgr.is_ready("copyc1", "BTCUSDT") and mgr.is_ready("copyc2", "BTCUSDT")
    assert mgr.confirmed("copyc1", "BTCUSDT") == 200
    assert await mgr.prepare_account("copyc1", ["BTCUSDT"]) == PrepareReport({"BTCUSDT": 200}, {})
    assert clients["copyc1"].bracket_calls == []


async def test_unavailable_bracket_rejects_divergent_or_partial_observations():
    clients = {
        "main": FakeLevClient(bracket_error=True),
        "copyc1": FakeLevClient(),
        "copyc2": FakeLevClient(),
    }
    mgr = make_lev_manager(clients, symbols=["BTCUSDT"], accounts=lambda: ["copyc1", "copyc2"])
    mgr.observe("copyc1", {"BTCUSDT": 200})
    await mgr.refresh_catalog(["BTCUSDT"])
    assert mgr._candidate.get("BTCUSDT") is None
    mgr.observe("copyc2", {"BTCUSDT": 100})
    await mgr.refresh_catalog(["BTCUSDT"])
    assert mgr._candidate.get("BTCUSDT") is None
    assert not mgr.is_ready("copyc1", "BTCUSDT") and not mgr.is_ready("copyc2", "BTCUSDT")


async def test_bulk_prepare_respects_bounded_concurrency():
    inflight = {"n": 0, "max": 0}

    class CountingClient(FakeLevClient):
        async def set_leverage(self, aid, sym, lev):
            inflight["n"] += 1
            inflight["max"] = max(inflight["max"], inflight["n"])
            await asyncio.sleep(0.001)
            inflight["n"] -= 1
            self.set_calls.append((aid, sym, lev))

    clients = {"main": CountingClient(), **{f"acc{i}": CountingClient() for i in range(20)}}
    syms = [f"SYM{i}" for i in range(5)]
    rep = await make_lev_manager(clients, symbols=syms, concurrency=2).prepare_account("acc0", syms)
    assert rep.failed == {} and inflight["max"] <= 2


async def test_worker_processes_pending_and_stops_cleanly():
    mgr, _ = await _setup(refresh=False, maintenance_interval_s=0.01)
    stop_event = asyncio.Event()
    worker = asyncio.create_task(mgr.run(stop_event))
    try:
        for _ in range(400):
            if mgr._candidate.get("BTCUSDT") is not None:
                break
            await asyncio.sleep(0.005)
        mgr.request_prepare("copyc1", "BTCUSDT")
        for _ in range(200):
            if mgr.is_ready("copyc1", "BTCUSDT"):
                break
            await asyncio.sleep(0.01)
        assert mgr.is_ready("copyc1", "BTCUSDT")
    finally:
        stop_event.set()
        await asyncio.wait_for(worker, timeout=5)
    assert worker.done() and not worker.cancelled()


async def test_observe_preserves_account_specific_fallback_confirmation():
    mgr, clients = await _setup(FakeLevClient(account_max=100, reject_first_post=True))
    assert await mgr.prepare_symbol("copyc1", "BTCUSDT") == 100
    assert mgr.is_ready("copyc1", "BTCUSDT")
    mgr.observe("copyc1", {"BTCUSDT": 100})
    assert mgr.is_ready("copyc1", "BTCUSDT") and mgr.confirmed("copyc1", "BTCUSDT") == 100
    clients["main"].account_max = 50
    await mgr.refresh_catalog(["BTCUSDT"])
    assert not mgr.is_ready("copyc1", "BTCUSDT")


async def test_unknown_outcome_confirmed_by_read_without_further_writes():
    mgr, clients = await _setup(FakeLevClient(timeout_first_post=True))
    assert await mgr.prepare_symbol("copyc1", "BTCUSDT") == 200
    assert mgr.is_ready("copyc1", "BTCUSDT")
    assert clients["copyc1"].set_calls == [] and clients["copyc1"].bracket_calls == []


async def test_unknown_outcome_not_applied_falls_back_after_read():
    c = FakeLevClient(account_max=100, timeout_first_post=True, risk_leverages=[250])
    mgr, _ = await _setup(c)
    assert await mgr.prepare_symbol("copyc1", "BTCUSDT") == 100
    assert mgr.is_ready("copyc1", "BTCUSDT") and c.set_calls == [("copyc1", "BTCUSDT", 100)]


async def test_unknown_outcome_with_unreadable_state_fails_closed():
    c = FakeLevClient(timeout_first_post=True, risk_error=True)
    mgr, _ = await _setup(c)
    with pytest.raises(LeverageError, match="configuration unreadable"):
        await mgr.prepare_symbol("copyc1", "BTCUSDT")
    assert c.set_calls == [] and c.bracket_calls == [] and not mgr.is_ready("copyc1", "BTCUSDT")


async def test_observe_confirms_effective_leverage_including_1x():
    mgr, _ = await _setup()
    assert mgr.is_ready("copyc1", "BTCUSDT") is False
    for lev in (1, 20, 13):
        mgr.observe("copyc1", {"BTCUSDT": lev})
        assert mgr.is_ready("copyc1", "BTCUSDT") and mgr.confirmed("copyc1", "BTCUSDT") == lev


async def test_prepare_never_upshifts_observed_leverage_toward_ceiling():
    c = FakeLevClient(account_max=20, risk_leverages=[1])
    mgr, _ = await _setup(c, main=FakeLevClient(account_max=20))
    assert await mgr.prepare_symbol("copyc1", "BTCUSDT") == 1
    assert c.set_calls == [] and mgr.is_ready("copyc1", "BTCUSDT") is True


async def test_operator_cap_1_prepares_and_stays_ready():
    c = FakeLevClient(account_max=20, risk_leverages=[1])
    mgr, _ = await _setup(c, main=FakeLevClient(account_max=20), operator_max_leverage=1)
    assert await mgr.prepare_symbol("copyc1", "BTCUSDT") == 1
    assert mgr.is_ready("copyc1", "BTCUSDT") is True


async def test_unanimous_1x_observed_fleet_never_seeds_1x_candidate():
    clients = {"copyc1": FakeLevClient(), "copyc2": FakeLevClient()}
    mgr = make_lev_manager(clients, symbols=["BTCUSDT"], accounts=lambda: ["copyc1", "copyc2"])
    mgr.observe("copyc1", {"BTCUSDT": 1})
    mgr.observe("copyc2", {"BTCUSDT": 1})
    assert mgr._seed_candidate_from_observed_accounts("BTCUSDT") is None
    assert not mgr.is_ready("copyc1", "BTCUSDT") and not mgr.is_ready("copyc2", "BTCUSDT")


async def test_unanimous_1x_seeds_candidate_when_operator_cap_is_1():
    clients = {"copyc1": FakeLevClient(), "copyc2": FakeLevClient()}
    mgr = make_lev_manager(
        clients, symbols=["BTCUSDT"], accounts=lambda: ["copyc1", "copyc2"], operator_max_leverage=1
    )
    mgr.observe("copyc1", {"BTCUSDT": 1})
    mgr.observe("copyc2", {"BTCUSDT": 1})
    assert mgr._seed_candidate_from_observed_accounts("BTCUSDT") is not None
