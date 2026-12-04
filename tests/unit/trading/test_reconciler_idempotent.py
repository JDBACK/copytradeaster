"""Reconciler idempotency: consistent state -> 0,0,0 commands; drift -> 1 then 0."""

from __future__ import annotations

from decimal import Decimal as D

import pytest

import copytradeaster.trading.coordinator as coordinator_mod
import copytradeaster.trading.reconciler as reconciler_mod
from copytradeaster.domain.models import PositionKey, RiskPolicy
from copytradeaster.master.projector import MasterState
from copytradeaster.storage.repositories import (
    AccountRepo,
    CommandRepo,
    CopyTradeRepo,
    OrderLinkRepo,
    SettingsRepo,
)
from copytradeaster.trading.coordinator import Coordinator, FollowerRuntime
from copytradeaster.trading.executor import Executor
from copytradeaster.trading.reconciler import Reconciler
from tests.unit.trading._helpers import (
    RoutingClient,
    build_recon_env,
    filters_provider,
    master_state,
)


def _fpos(qty: str = "0.019", stop: str = "64500"):
    return {PositionKey("BTCUSDT"): {"qty": D(qty), "stop": D(stop)}}


@pytest.fixture
async def env(db):
    return await build_recon_env(db)


async def test_consistent_state_creates_zero_commands_three_times(env):
    reconciler, fr, _ = env
    master = master_state()
    fr.client.positions = _fpos()
    for _ in range(3):
        assert (await reconciler.reconcile(master)).per_account["copyc1"] == 0
    assert fr.client.placed == []


async def test_drift_creates_one_close_then_zero(env):
    reconciler, fr, _ = env
    master = MasterState(available_usdt=D(1), positions={})
    fr.client.positions = _fpos()
    assert (await reconciler.reconcile(master)).per_account["copyc1"] >= 1
    assert "MARKET" in [p["type"] for p in fr.client.placed]
    assert (await reconciler.reconcile(master)).per_account["copyc1"] > 0
    fr.client.positions = {}
    assert (await reconciler.reconcile(master)).per_account["copyc1"] == 0


async def test_entry_drift_then_zero(env):
    reconciler, fr, _ = env
    master = master_state()
    assert (await reconciler.reconcile(master)).per_account["copyc1"] >= 1
    fr.client.positions = _fpos()
    assert (await reconciler.reconcile(master)).per_account["copyc1"] == 0


async def test_reconcile_evaluates_master_freshness_once_across_followers(db, monkeypatch):
    clock = [1_700_000_000.0]
    monkeypatch.setattr(coordinator_mod.time, "time", lambda: clock[0])
    monkeypatch.setattr(reconciler_mod, "RECOMPUTE_CONCURRENCY", 1)

    class _ClockAdvancingClient(RoutingClient):
        def __init__(self, advance_s: float = 0.0) -> None:
            super().__init__()
            self._advance_s, self._advanced = advance_s, False

        async def position_risk(self, aid: str, symbol: str | None = None):
            if self._advance_s and not self._advanced:
                self._advanced = True
                clock[0] += self._advance_s
            return await super().position_risk(aid, symbol)

    c1, c2 = _ClockAdvancingClient(advance_s=6.0), _ClockAdvancingClient()
    clients = {"f1": c1, "f2": c2}
    followers = [FollowerRuntime(aid, clients[aid], None) for aid in ("f1", "f2")]
    for aid in ("f1", "f2"):
        await AccountRepo(db).upsert(aid, "follower", aid, f"0x{aid}")
        await SettingsRepo(db).upsert_policy(RiskPolicy(D("0.01"), 20, D("0.01")), aid)
    settings = SettingsRepo(db)
    ex = Executor(
        lambda aid: clients[aid], CommandRepo(db), OrderLinkRepo(db), {}, settings=settings
    )
    coord = Coordinator(
        followers,
        settings,
        ex,
        CopyTradeRepo(db),
        OrderLinkRepo(db),
        filters_provider,
        settings,
        ["BTCUSDT"],
        D("0.001"),
        "MARK_PRICE",
        stale_master_ms=5_000,
    )
    reconciler = Reconciler(coord)

    fresh = master_state()
    fresh.event_time = int((clock[0] - 1.0) * 1000)
    rep = await reconciler.reconcile(fresh)
    assert rep.per_account["f1"] >= 1 and rep.per_account["f2"] >= 1
    assert any(p["type"] == "MARKET" for p in c1.placed) and any(
        p["type"] == "MARKET" for p in c2.placed
    )

    c1.placed.clear()
    c2.placed.clear()
    stale = master_state()
    stale.event_time = int((clock[0] - 10.0) * 1000)
    stale_rep = await reconciler.reconcile(stale)
    assert stale_rep.per_account == {"f1": 0, "f2": 0} and c1.placed == [] and c2.placed == []
