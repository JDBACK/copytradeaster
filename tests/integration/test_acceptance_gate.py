"""Adversarial acceptance-gate scenarios (docs/ARCHITECTURE.md)."""

from __future__ import annotations

import asyncio
from decimal import Decimal as D

import pytest

from copytradeaster.app import App
from copytradeaster.domain.models import (
    AccountState,
    PositionKey,
    PositionState,
    PosSide,
    ProtectiveOrder,
    RiskPolicy,
    Side,
    SkipReason,
)
from copytradeaster.master.projector import MasterDelta, MasterProjector, MasterState
from copytradeaster.storage.database import Database
from copytradeaster.storage.repositories import (
    AccountRepo,
    CommandRepo,
    OrderLinkRepo,
    SettingsRepo,
)
from copytradeaster.trading.executor import MarketRecoveryContext, resolve_boot_unknowns
from tests.integration.fake_aster import (
    FakeAster,
    FakeOrder,
    build_e2e_stack,
    order_trade,
    stop_new,
)
from tests.support.factories import make_position

FIDS = ["copyc1", "copyc2"]


def build_stack(db: Database, fake: FakeAster, fids: list[str] = FIDS):
    return build_e2e_stack(db, fake, fids, with_on_confirmed=True)


@pytest.fixture
async def env(db: Database):
    fake = FakeAster(fill_price=D("65000"))
    fake.add_account("main", D("100000"))
    for fid in FIDS:
        fake.add_account(fid, D("1000"))
        await AccountRepo(db).upsert(fid, "follower", fid, f"0x{fid}")
        await SettingsRepo(db).upsert_policy(RiskPolicy(D("0.01"), 20, D("0.01")), fid)
    projector, coordinator = build_stack(db, fake)
    return projector, coordinator, fake, db


def follower_qty(fake: FakeAster, account_id: str) -> D:
    return fake.positions.get((account_id, "BTCUSDT:BOTH"), D(0))


def resting_stops(fake: FakeAster, account_id: str, otype: str = "STOP_MARKET") -> list[FakeOrder]:
    prefix = f"{account_id}|"
    return [
        o
        for k, o in fake.orders.items()
        if k.startswith(prefix) and o.status == "NEW" and o.type == otype
    ]


def _cancel_cond(e: int, coid: str, sp: str, *, o: str = "STOP_MARKET", i: int = 101) -> dict:
    return order_trade(E=e, c=coid, x="CANCELED", X="CANCELED", o=o, ot=o, sp=sp, i=i)


async def open_master_long(projector: MasterProjector, E: int = 1000, qty: str = "1") -> None:
    await projector.apply_raw(
        order_trade(E=E, x="TRADE", X="FILLED", l=qty, z=qty, ap="65000", L="65000", q=qty)
    )
    await projector.apply_raw(stop_new(E=E + 10, c=f"m-stop-{E}", sp="64500"))


class TestPersistedBasis:
    async def test_restart_after_missed_partial_close_reduces(self, env) -> None:
        projector, _, fake, db = env
        await open_master_long(projector)
        assert follower_qty(fake, "copyc1") == D("0.019")
        projector2, coordinator2 = build_stack(db, fake)

        class MasterSnapshot:
            server_time = fake.server_time
            balance = fake.balance

            async def position_risk(self, _aid, symbol=None):
                del symbol
                kw = {"entry_price": "65000", "mark_price": "65100", "leverage": 20}
                return [
                    make_position(
                        "BTCUSDT", "0.5", liquidation_price="100", margin_type="cross", **kw
                    )
                ]

            async def open_orders(self, _aid, symbol=None):
                del symbol
                return []

        await projector2.rebuild_full(MasterSnapshot(), "main")
        await coordinator2.on_master_delta(MasterDelta(frozenset({"*"}), projector2.state))
        await asyncio.sleep(0)
        assert follower_qty(fake, "copyc1") == D("0.009")

    async def test_two_equal_reductions_both_execute(self, env) -> None:
        projector, _, fake, _ = env
        await open_master_long(projector)
        await asyncio.sleep(0)
        closes_before = sum(1 for a, _ in fake.placed_log if a == "copyc1")
        for ev_time in (1200, 1300):
            await projector.apply_raw(
                order_trade(
                    E=ev_time,
                    S="SELL",
                    x="TRADE",
                    X="FILLED",
                    l="0.25",
                    z="0.25",
                    ap="65100",
                    L="65100",
                    q="0.25",
                )
            )
            await asyncio.sleep(0)
        assert follower_qty(fake, "copyc1") == D("0.009")
        assert sum(1 for a, _ in fake.placed_log if a == "copyc1") - closes_before >= 2

    async def test_stop_move_away_and_back_executes_twice(self, env) -> None:
        projector, _, fake, _ = env
        await open_master_long(projector)
        await projector.apply_raw(stop_new(E=1400, c="m-stop-b", sp="64000", i=202))
        await projector.apply_raw(_cancel_cond(1401, "m-stop-1000", "64500", i=101))
        await asyncio.sleep(0)
        assert {o.stop_price for o in resting_stops(fake, "copyc1")} == {D("64000")}

        await projector.apply_raw(stop_new(E=1500, c="m-stop-a", sp="64500", i=203))
        await projector.apply_raw(_cancel_cond(1501, "m-stop-b", "64000", i=202))
        await asyncio.sleep(0)
        assert {o.stop_price for o in resting_stops(fake, "copyc1")} == {D("64500")}

    async def test_same_target_reconciles_after_confirmed_stop_drifts(self, env) -> None:
        projector, coordinator, fake, _ = env
        await open_master_long(projector)
        placed_before = len(fake.placed_log)
        for order in resting_stops(fake, "copyc1"):
            order.status = "CANCELED"
        await coordinator.on_master_delta(MasterDelta(frozenset({"BTCUSDT"}), projector.state))
        await asyncio.sleep(0)
        assert len(fake.placed_log) > placed_before
        assert {o.stop_price for o in resting_stops(fake, "copyc1")} == {D("64500")}


class TestCrashWindows:
    async def test_boot_resolves_sending_and_submitted_without_duplicate(
        self, db: Database
    ) -> None:
        fake = FakeAster(fill_price=D("65000"))
        commands, links = CommandRepo(db), OrderLinkRepo(db)
        await commands.insert(
            "k-send",
            "copyc1",
            None,
            "MARKET_OPEN",
            '{"symbol":"BTCUSDT","side":"BUY","type":"MARKET","quantity":"0.01"}',
            1,
            "ct-send",
        )
        ctx = MarketRecoveryContext("BTCUSDT", PosSide.BOTH, D(0), D("0.01"))
        await commands.set_recovery_context("k-send", ctx.to_json())
        await commands.set_status("k-send", "SENDING")
        await commands.insert(
            "k-sub", "copyc1", None, "PLACE_STOP", '{"symbol":"BTCUSDT"}', 2, "ct-sub"
        )
        await commands.set_status("k-sub", "SUBMITTED")
        fake.orders["copyc1|ct-sub"] = FakeOrder(
            "BTCUSDT", Side.SELL, "STOP_MARKET", D("0.01"), client_order_id="ct-sub"
        )
        placed_before = list(fake.placed_log)
        report = await resolve_boot_unknowns(lambda _aid: fake, commands, links)
        assert report.confirmed == 1 and report.unresolved == 0
        assert (await commands.get("k-sub"))["status"] == "CONFIRMED"
        assert (await commands.get("k-send"))["status"] == "FAILED"
        assert fake.placed_log == placed_before
        assert await links.by_follower_coid("copyc1", "ct-sub") is not None


class TestPauseAndRisk:
    async def test_app_pause_flag_blocks_entries_but_allows_later_entry(self, env) -> None:
        projector, _, fake, db = env
        settings = SettingsRepo(db)
        await settings.set_flag("allow_new_entries", "false")
        await open_master_long(projector)
        await asyncio.sleep(0)
        for fid in FIDS:
            assert follower_qty(fake, fid) == 0, fid
        await settings.set_flag("allow_new_entries", "true")
        await open_master_long(projector, E=3000, qty="0.5")
        await asyncio.sleep(0)
        assert follower_qty(fake, "copyc1") > 0

    async def test_deviation_gate_blocks_far_entry(self, env) -> None:
        _, coordinator, *_ = env
        key = PositionKey("BTCUSDT", PosSide.BOTH)
        stop = ProtectiveOrder(
            "m-stop", 1, "STOP_MARKET", Side.SELL, D("64500"), True, False, "MARK_PRICE"
        )
        mpos = PositionState(
            key, D(1), D("65000"), 20, D("65800"), D(0), stop=stop, margin_type="CROSSED"
        )
        master = MasterState(D(100000), {key: mpos})
        actual = AccountState("copyc1", D("1000"), {}, [])
        targets, skips = await coordinator.targets_for(
            "copyc1", master, actual, RiskPolicy(D("0.01"), 20, D("0.01"))
        )
        assert [s.reason for s in skips] == [SkipReason.ENTRY_DEVIATION] and targets == []

    async def test_post_fill_worse_price_is_capped(self, env) -> None:
        projector, _, fake, _ = env
        await open_master_long(projector)
        assert follower_qty(fake, "copyc1") == D("0.019")
        for fid in FIDS:
            fake.entry_prices[(fid, "BTCUSDT:BOTH")] = D("65550")
        await projector.apply_raw(stop_new(E=5000, c="m-x", sp="64499", i=301))
        await asyncio.sleep(0)
        assert follower_qty(fake, "copyc1") <= D("0.009")


class TestProtectionConvergence:
    async def test_tp_removal_propagates_to_followers(self, env) -> None:
        projector, _, fake, _ = env
        await open_master_long(projector)
        await projector.apply_raw(
            stop_new(
                E=6000,
                c="m-tp",
                sp="70000",
                S="SELL",
                o="TAKE_PROFIT_MARKET",
                ot="TAKE_PROFIT_MARKET",
                i=401,
            )
        )
        await asyncio.sleep(0)
        assert resting_stops(fake, "copyc1", "TAKE_PROFIT_MARKET"), "follower TP expected"
        await projector.apply_raw(
            _cancel_cond(6010, "m-tp", "70000", o="TAKE_PROFIT_MARKET", i=401)
        )
        await asyncio.sleep(0)
        assert resting_stops(fake, "copyc1", "TAKE_PROFIT_MARKET") == []

    async def test_orphan_protection_cleaned_on_flat(self, db: Database) -> None:
        fake = FakeAster(fill_price=D("65000"))
        fake.add_account("copyc1", D("1000"))
        await AccountRepo(db).upsert("copyc1", "follower", "copyc1", "0xu")
        await SettingsRepo(db).upsert_policy(RiskPolicy(D("0.01"), 20, D("0.01")), "copyc1")
        _, coordinator = build_stack(db, fake, fids=["copyc1"])
        fake.orders["copyc1|ct-orphan"] = FakeOrder(
            "BTCUSDT",
            Side.SELL,
            "STOP_MARKET",
            D("0.01"),
            stop_price=D("64000"),
            reduce_only=True,
            client_order_id="ct-orphan",
        )
        placed_before = list(fake.placed_log)
        await coordinator.on_master_delta(MasterDelta(frozenset({"*"}), MasterState(D(100000), {})))
        await asyncio.sleep(0)
        assert fake.orders["copyc1|ct-orphan"].status == "CANCELED"
        assert fake.placed_log == placed_before

    async def test_stop_in_profit_transferred(self, env) -> None:
        projector, _, fake, _ = env
        await open_master_long(projector)
        key = PositionKey("BTCUSDT", PosSide.BOTH)
        fake.positions[("main", "BTCUSDT:BOTH")] = D("1")
        fake.entry_prices[("main", "BTCUSDT:BOTH")] = D("65000")
        fake.set_price(D("66500"))
        await projector.refresh_mark_prices(fake, "main", {"BTCUSDT"})
        assert projector.state.positions[key].mark_price == D("66500")
        await projector.apply_raw(stop_new(E=7000, c="m-profit", sp="66200", i=501))
        await projector.apply_raw(_cancel_cond(7001, "m-stop-1000", "64500", i=101))
        await asyncio.sleep(0)
        stops = {o.stop_price for o in resting_stops(fake, "copyc1")}
        assert stops == {D("66200")}, stops


class TestMasterCriticalRecovery:
    async def test_margin_call_resnapshots_and_reconciles_immediately(self, env) -> None:
        projector, coordinator, fake, _ = env
        await open_master_long(projector)
        assert follower_qty(fake, "copyc1") > 0
        reasons: list[str] = []

        async def on_critical(reason: str) -> None:
            reasons.append(reason)
            await projector.rebuild_full(fake, "main")
            await coordinator.on_master_delta(MasterDelta(frozenset({"*"}), projector.state))

        projector._on_critical = on_critical
        await projector.apply_raw({"e": "MARGIN_CALL", "E": 8000, "cw": "100", "p": []})
        await asyncio.sleep(0)
        assert reasons == ["margin_call"]
        assert projector.state.positions == {} and follower_qty(fake, "copyc1") == 0


class TestFailClosed:
    async def test_unknown_account_never_routes_to_master(self) -> None:
        app = App.__new__(App)
        app.followers, app.master_client = [], object()
        with pytest.raises(KeyError):
            app._client_for("ghost-account")
