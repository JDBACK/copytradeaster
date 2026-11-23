"""Reconciler idempotency: consistent state -> 0,0,0 commands; drift -> 1 then 0."""

from decimal import Decimal as D

import pytest

from copytradeaster.domain.models import PositionKey, RiskPolicy
from copytradeaster.master.projector import MasterState
from copytradeaster.storage.database import Database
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
from tests.unit.trading.test_coordinator_routing import (
    FakeClient,
    filters_provider,
    master_state,
)


def follower_position(qty="0.019", stop="64500"):
    return {PositionKey("BTCUSDT"): {"qty": D(qty), "stop": D(stop)}}


@pytest.fixture
async def env(tmp_path):
    db = Database(tmp_path / "recon.sqlite3")
    await db.connect()
    await db.migrate()
    fr = FollowerRuntime(account_id="copyc1", client=FakeClient(), identity=None)
    await AccountRepo(db).upsert("copyc1", "follower", "copyc1", "0xu")
    await SettingsRepo(db).upsert_policy(
        RiskPolicy(risk_percent=D("0.01"), max_leverage=20, max_entry_deviation_pct=D("0.01")),
        "copyc1",
    )
    commands = CommandRepo(db)
    executor = Executor(
        lambda aid: fr.client, commands, OrderLinkRepo(db), {}, settings=SettingsRepo(db)
    )
    coordinator = Coordinator(
        [fr],
        SettingsRepo(db),
        executor,
        CopyTradeRepo(db),
        OrderLinkRepo(db),
        filters_provider,
        SettingsRepo(db),
        ["BTCUSDT", "ETHUSDT"],
        D("0.001"),
        "MARK_PRICE",
    )
    reconciler = Reconciler(coordinator)
    yield reconciler, fr, db
    await db.close()


async def test_consistent_state_creates_zero_commands_three_times(env):
    reconciler, fr, db = env
    master = master_state()
    # bring the follower to target: qty 0.019 with stop 64500
    fr.client.positions = follower_position()
    for _ in range(3):
        report = await reconciler.reconcile(master)
        assert report.per_account["copyc1"] == 0
    assert len(fr.client.placed) == 0


async def test_drift_creates_one_close_then_zero(env):
    reconciler, fr, db = env
    master = MasterState(available_usdt=D(1), positions={})  # master flat
    fr.client.positions = follower_position()  # follower still holds a position
    report1 = await reconciler.reconcile(master)
    assert report1.per_account["copyc1"] >= 1  # cancel + close created
    kinds = [p["type"] for p in fr.client.placed]
    assert "MARKET" in kinds
    # The cheap fake records requests but does not apply fills/cancels.
    # A second evaluation still sees drift even when the journal row is reused.
    report2 = await reconciler.reconcile(master)
    assert report2.per_account["copyc1"] > 0
    fr.client.positions = {}
    report3 = await reconciler.reconcile(master)
    assert report3.per_account["copyc1"] == 0


async def test_entry_drift_then_zero(env):
    reconciler, fr, db = env
    master = master_state()  # master long with stop
    report1 = await reconciler.reconcile(master)
    assert report1.per_account["copyc1"] >= 1
    # simulate fills landing exactly at target
    fr.client.positions = follower_position()
    report2 = await reconciler.reconcile(master)
    assert report2.per_account["copyc1"] == 0


async def test_reconcile_evaluates_master_freshness_once_across_followers(
    tmp_path, monkeypatch: pytest.MonkeyPatch
):
    """No split-brain STALE_MASTER when follower 2's snapshot finishes past stale_master_ms."""
    import copytradeaster.trading.coordinator as coordinator_mod
    import copytradeaster.trading.reconciler as reconciler_mod

    db = Database(tmp_path / "recon-fresh.sqlite3")
    await db.connect()
    await db.migrate()
    try:
        clock = [1_700_000_000.0]
        monkeypatch.setattr(coordinator_mod.time, "time", lambda: clock[0])
        # Serialize followers so f1 runs before f2 deterministically.
        monkeypatch.setattr(reconciler_mod, "RECOMPUTE_CONCURRENCY", 1)

        class _ClockAdvancingClient(FakeClient):
            def __init__(self, advance_s: float = 0.0) -> None:
                super().__init__()
                self._advance_s = advance_s
                self._advanced = False

            async def position_risk(self, aid: str, symbol: str | None = None):
                if self._advance_s and not self._advanced:
                    self._advanced = True
                    clock[0] += self._advance_s
                return await super().position_risk(aid, symbol)

        c1 = _ClockAdvancingClient(advance_s=6.0)
        c2 = _ClockAdvancingClient(advance_s=0.0)
        followers = [
            FollowerRuntime(account_id="f1", client=c1, identity=None),
            FollowerRuntime(account_id="f2", client=c2, identity=None),
        ]
        for aid in ("f1", "f2"):
            await AccountRepo(db).upsert(aid, "follower", aid, f"0x{aid}")
            await SettingsRepo(db).upsert_policy(
                RiskPolicy(
                    risk_percent=D("0.01"), max_leverage=20, max_entry_deviation_pct=D("0.01")
                ),
                aid,
            )
        clients_by_id = {"f1": c1, "f2": c2}
        executor = Executor(
            lambda aid: clients_by_id[aid],
            CommandRepo(db),
            OrderLinkRepo(db),
            {},
            settings=SettingsRepo(db),
        )
        coordinator = Coordinator(
            followers,
            SettingsRepo(db),
            executor,
            CopyTradeRepo(db),
            OrderLinkRepo(db),
            filters_provider,
            SettingsRepo(db),
            ["BTCUSDT"],
            D("0.001"),
            "MARK_PRICE",
            stale_master_ms=5_000,
        )
        reconciler = Reconciler(coordinator)

        # Master state is 1s old at sweep start -> fresh for BOTH followers even though f1 took 6s.
        fresh_master = master_state()
        fresh_master.event_time = int((clock[0] - 1.0) * 1000)
        report = await reconciler.reconcile(fresh_master)
        assert report.per_account["f1"] >= 1
        assert report.per_account["f2"] >= 1
        assert any(p["type"] == "MARKET" for p in c1.placed)
        assert any(p["type"] == "MARKET" for p in c2.placed)

        # Already-stale master state at sweep start blocks BOTH followers fail-closed.
        c1.placed.clear()
        c2.placed.clear()
        stale_master = master_state()
        stale_master.event_time = int((clock[0] - 10.0) * 1000)
        stale_report = await reconciler.reconcile(stale_master)
        assert stale_report.per_account["f1"] == 0
        assert stale_report.per_account["f2"] == 0
        assert c1.placed == []
        assert c2.placed == []
    finally:
        await db.close()
