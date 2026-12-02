"""Regression tests for all 9 verified Phase-1 Mainnet /interrogate fixes (#143, #146, #147)."""

from __future__ import annotations

import asyncio
import time
from datetime import UTC, datetime
from decimal import Decimal
from pathlib import Path

import pytest
from eth_account import Account

from copytradeaster.app import App
from copytradeaster.application.adapters_runtime import build_stage2_composition
from copytradeaster.application.models import ServiceUnavailableError
from copytradeaster.aster.models import (
    AgentDTO,
    BalanceDTO,
    ExchangeInfo,
    LeverageBracketDTO,
    LeverageBracketResponse,
    OrderDTO,
    SymbolFilterDTO,
    SymbolInfoDTO,
)
from copytradeaster.aster.trading_api import AsterError, PlaceOrderRequest
from copytradeaster.bridge.protocol import BridgeHeartbeatPayload, BridgeMasterStatePayload
from copytradeaster.bridge.source import SignalBridgeSource
from copytradeaster.config import Settings
from copytradeaster.domain.models import (
    AccountState,
    PositionKey,
    PositionState,
    PosSide,
    ProtectiveOrder,
    RiskPolicy,
    Side,
    SkipReason,
    SymbolFilters,
)
from copytradeaster.history.protection import load_protection_facts, protection_events
from copytradeaster.master.projector import MasterDelta, MasterState
from copytradeaster.onboarding.models import DirectOnboardingConfig
from copytradeaster.onboarding.preflight import run_mainnet_preflight
from copytradeaster.storage.database import Database
from copytradeaster.storage.history import HistoryRepository, HistoryScope
from copytradeaster.storage.repositories import (
    CommandRepo,
    CopyTradeRepo,
    OrderLinkRepo,
    SettingsRepo,
    SyncBasisRepo,
    TelegramUserRepo,
)
from copytradeaster.trading.coordinator import Coordinator, FollowerRuntime
from copytradeaster.trading.executor import Executor
from copytradeaster.trading.leverage import LeverageManager
from copytradeaster.trading.planner import build_plan, quantize_price_to_tick
from copytradeaster.trading.target_builder import TargetBuildContext, build_targets
from tests.integration.fake_aster import FakeAster, btc_filters

D = Decimal
ENC_KEY = "11" * 32


class StrictAster(FakeAster):
    """FakeAster enforcing real AsterDex -4014 tickSize and -2021 immediate trigger rules."""

    def __init__(self, fill_price: Decimal, *, tick_size: Decimal | None = None) -> None:
        super().__init__(fill_price=fill_price)
        self.tick_size = tick_size if tick_size is not None else D("0.1")
        self.market_open_count = 0
        self.market_close_count = 0
        self.stop_rejections: list[tuple[int, Decimal]] = []

    async def place_order(self, account_id: str, req: PlaceOrderRequest):
        if req.type in ("STOP_MARKET", "STOP") and req.stop_price is not None:
            if self.tick_size > 0 and (req.stop_price % self.tick_size) != 0:
                self.stop_rejections.append((-4014, req.stop_price))
                raise AsterError(-4014, f"tick invalid: {req.stop_price}", 400)
            if req.side == Side.SELL and req.stop_price >= self.price:
                self.stop_rejections.append((-2021, req.stop_price))
                raise AsterError(-2021, "Order would immediately trigger.", 400)
            if req.side == Side.BUY and req.stop_price <= self.price:
                self.stop_rejections.append((-2021, req.stop_price))
                raise AsterError(-2021, "Order would immediately trigger.", 400)
        order = await super().place_order(account_id, req)
        if req.type == "MARKET":
            is_open = (req.position_side == PosSide.LONG and req.side == Side.BUY) or (
                req.position_side == PosSide.SHORT and req.side == Side.SELL
            )
            if is_open:
                self.market_open_count += 1
            else:
                self.market_close_count += 1
        return order


async def _make_coord(
    fake: FakeAster,
    *,
    extra_filters: dict[str, SymbolFilters] | None = None,
    operator_max_leverage: int | None = None,
    allow_naked_positions: bool = True,
    order_observer=None,
):
    db = Database(Path(":memory:"))
    await db.connect()
    await db.migrate()
    settings = SettingsRepo(db)
    trades = CopyTradeRepo(db)
    links = OrderLinkRepo(db)
    commands = CommandRepo(db)
    basis = SyncBasisRepo(db)
    await db.execute_write(
        "INSERT INTO accounts(id, role, label, user_address, enabled)"
        " VALUES ('f1', 'follower', 'f1', '0x0000000000000000000000000000000000000001', 1)"
    )
    policy = RiskPolicy(
        risk_percent=D("0.02"),
        max_leverage=50,
        max_entry_deviation_pct=D("0.50"),
        enabled=True,
        allow_new_entries=True,
    )
    await settings.upsert_policy(policy, "f1")
    filters = {"BTCUSDT": btc_filters(tick="0.1")}
    if extra_filters:
        filters.update(extra_filters)
    executor = Executor(
        lambda _aid: fake, commands, links, {}, settings=settings, order_observer=order_observer
    )
    fr = FollowerRuntime(account_id="f1", client=fake, identity=None)
    coord = Coordinator(
        followers=[fr],
        settings=settings,
        executor=executor,
        trades=trades,
        links=links,
        filters_provider=lambda: filters,
        app_flags=settings,
        symbol_whitelist=list(filters.keys()),
        fee_buffer_pct=D("0.001"),
        working_type="MARK_PRICE",
        basis=basis,
        operator_max_leverage=operator_max_leverage,
        sizing_mode="deposit_share",
        allow_naked_positions=allow_naked_positions,
        allow_dynamic_symbols=True,
    )
    return db, coord, fr, trades, basis, commands, policy


def _bridge_settings(db_path: Path) -> Settings:
    return Settings(
        _env_file=None,
        encryption_key=ENC_KEY,
        db_path=db_path,
        position_mode="HEDGE",
        master_source="signal_bridge",
        sizing_mode="deposit_share",
        allow_naked_positions=True,
        allow_dynamic_symbols=True,
        symbol_whitelist=["BTCUSDT"],
        bridge_enabled=True,
        bridge_token="test-bridge-secret",
        bridge_stale_seconds=45,
        reentry_prompt_enabled=True,
        telegram_notifications_enabled=False,
    )


async def test_fix1_partial_close_and_margin_topup_survive_unrelated_tp_failure():
    """#146 #1 & #5C: failed PLACE_TP must not block master_ref_abs update or margin parity."""
    fake = FakeAster(fill_price=D("60000"))
    fake.add_account("f1", D("100"))
    fake.margin_types[("f1", "BTCUSDT")] = "ISOLATED"
    fake.symbol_leverages[("f1", "BTCUSDT")] = 20
    fake.max_leverages["BTCUSDT"] = 100
    fake.positions[("f1", "BTCUSDT:LONG")] = D("0.004")
    fake.entry_prices[("f1", "BTCUSDT:LONG")] = D("60000")
    fake.fail_order_types[("f1", "TAKE_PROFIT_MARKET")] = 99

    db, coord, fr, trades, basis, _cmds, _pol = await _make_coord(fake)
    try:
        await trades.open_trade("BTCUSDT", "LONG", None, direction=1)
        await basis.upsert_ref("f1", "BTCUSDT", "LONG", D("0.4"))
        key = PositionKey("BTCUSDT", PosSide.LONG)
        master = MasterState(
            available_usdt=D("1000"),
            equity_usdt=D("2000"),
            positions={
                key: PositionState(
                    key=key,
                    qty=D("0.2"),
                    entry_price=D("60000"),
                    leverage=20,
                    mark_price=D("60000"),
                    liquidation_price=D("57000"),
                    stop=ProtectiveOrder(
                        "m-sl", 1, "STOP_MARKET", Side.SELL, D("58500"), False, True, "MARK_PRICE"
                    ),
                    take_profit=ProtectiveOrder(
                        "m-tp",
                        2,
                        "TAKE_PROFIT_MARKET",
                        Side.SELL,
                        D("66666"),
                        False,
                        True,
                        "MARK_PRICE",
                    ),
                    margin_type="ISOLATED",
                    isolated_margin=D("600"),
                    isolated_wallet=D("600"),
                    deposit_share=D("0.30"),
                )
            },
        )
        for _ in range(4):
            await coord.recompute_follower(fr, MasterDelta(frozenset({"BTCUSDT"}), master))
        assert fake.positions[("f1", "BTCUSDT:LONG")] == D("0.002")
        row = await basis.get("f1", "BTCUSDT", "LONG")
        assert row is not None and D(str(row["master_ref_abs"])) == D("0.2")
    finally:
        await db.close()

    # Subcase #5C: fresh open with failing PLACE_TP still applies immediate parity top-up.
    fake2 = FakeAster(fill_price=D("63000"))
    fake2.add_account("f1", D("100"))
    fake2.deduct_used_margin = True
    fake2.margin_types[("f1", "BTCUSDT")] = "ISOLATED"
    fake2.symbol_leverages[("f1", "BTCUSDT")] = 50
    fake2.max_leverages["BTCUSDT"] = 100
    fake2.fail_order_types[("f1", "TAKE_PROFIT_MARKET")] = 99
    db2, coord2, fr2, trades2, _b2, _c2, _p2 = await _make_coord(fake2)
    try:
        await trades2.open_trade("BTCUSDT", "LONG", None, direction=1)
        key = PositionKey("BTCUSDT", PosSide.LONG)
        m_open = MasterState(
            available_usdt=D("1400"),
            equity_usdt=D("2000"),
            positions={
                key: PositionState(
                    key=key,
                    qty=D("0.2"),
                    entry_price=D("60000"),
                    leverage=50,
                    mark_price=D("63000"),
                    liquidation_price=D("57000"),
                    stop=ProtectiveOrder(
                        "m-sl", 1, "STOP_MARKET", Side.SELL, D("58800"), False, True, "MARK_PRICE"
                    ),
                    take_profit=ProtectiveOrder(
                        "m-tp",
                        2,
                        "TAKE_PROFIT_MARKET",
                        Side.SELL,
                        D("62900"),
                        False,
                        True,
                        "MARK_PRICE",
                    ),
                    margin_type="ISOLATED",
                    isolated_margin=D("600"),
                    isolated_wallet=D("600"),
                    deposit_share=D("0.30"),
                )
            },
        )
        await coord2.recompute_follower(fr2, MasterDelta(frozenset({"BTCUSDT"}), m_open))
        snap = await coord2.snapshot_follower(fr2)
        assert snap.positions[key].isolated_wallet == D("60.00")
        assert len(fake2.margin_adjust_log) == 1
    finally:
        await db2.close()


async def test_fix2_tick_quantization_live_mark_guard_and_unsafe_entry_latch():
    """#146 #2A/#2B/#2C: snap stopPrice to tick, check live Aster mark, and stop churn loops."""
    assert quantize_price_to_tick(D("59100.05"), D("0.1"), round_up=False) == D("59100.0")
    assert quantize_price_to_tick(D("59100.05"), D("0.1"), round_up=True) == D("59100.1")

    # 2A: Cross-exchange mark skew (BitBase 59150 > SL 59100 >= Aster 59080) -> 0 opens.
    fake = StrictAster(fill_price=D("59080"), tick_size=D("0.1"))
    fake.add_account("f1", D("100"))
    fake.margin_types[("f1", "BTCUSDT")] = "ISOLATED"
    fake.symbol_leverages[("f1", "BTCUSDT")] = 20
    fake.max_leverages["BTCUSDT"] = 100
    db, coord, fr, trades, _b, _c, _p = await _make_coord(fake, allow_naked_positions=False)
    try:
        await trades.open_trade("BTCUSDT", "LONG", None, direction=1)
        key = PositionKey("BTCUSDT", PosSide.LONG)
        m_skew = MasterState(
            available_usdt=D("1400"),
            equity_usdt=D("2000"),
            positions={
                key: PositionState(
                    key=key,
                    qty=D("0.2"),
                    entry_price=D("59150"),
                    leverage=20,
                    mark_price=D("59150"),
                    liquidation_price=D("56200"),
                    stop=ProtectiveOrder(
                        "m-sl", 1, "STOP_MARKET", Side.SELL, D("59100"), False, True, "MARK_PRICE"
                    ),
                    margin_type="ISOLATED",
                    isolated_margin=D("591.5"),
                    isolated_wallet=D("591.5"),
                    deposit_share=D("0.29575"),
                )
            },
        )
        for _ in range(3):
            await coord.recompute_follower(fr, MasterDelta(frozenset({"BTCUSDT"}), m_skew))
        assert fake.market_open_count == 0
        assert fake.stop_rejections == []
    finally:
        await db.close()

    # 2B & 2C: Unquantized 59100.05 snaps cleanly to 59100.0 with 0 -4014 rejections;
    # and if STOP_MARKET fails post-fill, anti-churn latch stops repeat open/close until SL moves.
    fake2 = StrictAster(fill_price=D("60000"), tick_size=D("0.1"))
    fake2.add_account("f1", D("100"))
    fake2.margin_types[("f1", "BTCUSDT")] = "ISOLATED"
    fake2.symbol_leverages[("f1", "BTCUSDT")] = 20
    fake2.max_leverages["BTCUSDT"] = 100
    db2, coord2, fr2, trades2, _b2, _c2, _p2 = await _make_coord(fake2, allow_naked_positions=False)
    try:
        await trades2.open_trade("BTCUSDT", "LONG", None, direction=1)
        key = PositionKey("BTCUSDT", PosSide.LONG)
        m_unq = MasterState(
            available_usdt=D("1400"),
            equity_usdt=D("2000"),
            positions={
                key: PositionState(
                    key=key,
                    qty=D("0.2"),
                    entry_price=D("60000"),
                    leverage=20,
                    mark_price=D("60000"),
                    liquidation_price=D("57000"),
                    stop=ProtectiveOrder(
                        "m-sl",
                        1,
                        "STOP_MARKET",
                        Side.SELL,
                        D("59100.05"),
                        False,
                        True,
                        "MARK_PRICE",
                    ),
                    margin_type="ISOLATED",
                    isolated_margin=D("600"),
                    isolated_wallet=D("600"),
                    deposit_share=D("0.30"),
                )
            },
        )
        fake2.fail_order_types[("f1", "STOP_MARKET")] = 10  # force SAFETY_UNPROTECTED_ENTRY
        for _ in range(4):
            await coord2.recompute_follower(fr2, MasterDelta(frozenset({"BTCUSDT"}), m_unq))
        # Opened & flattened ONCE, then latched -> sweeps 2..4 do ZERO churn!
        assert fake2.market_open_count == 1
        assert fake2.market_close_count == 1
        assert fake2.stop_rejections == []

        # Leader moves SL to a new price & exchange stops rejecting -> latch clears cleanly!
        fake2.fail_order_types.clear()
        m_moved = m_unq.snapshot_copy()
        m_moved.positions[key].stop = ProtectiveOrder(
            "m-sl2", 2, "STOP_MARKET", Side.SELL, D("59200.05"), False, True, "MARK_PRICE"
        )
        await coord2.recompute_follower(fr2, MasterDelta(frozenset({"BTCUSDT"}), m_moved))
        snap2 = await coord2.snapshot_follower(fr2)
        assert snap2.positions[key].qty == D("0.010")
        assert snap2.positions[key].stop is not None
        assert snap2.positions[key].stop.stop_price == D("59200.0")
        assert fake2.stop_rejections == []
    finally:
        await db2.close()


async def test_fix3_scrolled_closed_offline_freeze_heartbeat_mismatch_and_share_cap(tmp_path):
    """#143 #1/#2B/#3/#5B & #146 #3: scrolled CLOSED, offline freeze, heartbeat mismatch, cap."""
    db = Database(tmp_path / "bridge.sqlite3")
    await db.connect()
    await db.migrate()
    trades = CopyTradeRepo(db)
    source = SignalBridgeSource(trades=trades, on_delta=lambda _d: asyncio.sleep(0))
    try:
        # 1. Scrolled explicit CLOSED removes closed leg while freezing unseen legs.
        p1 = BridgeMasterStatePayload.model_validate(
            {
                "schema_version": 1,
                "source": "pentagonstream",
                "epoch": "ep1",
                "seq": 1,
                "sent_at_ms": 1_700_000_000_000,
                "captured_at_ms": 1_700_000_000_000,
                "stream_is_live": True,
                "is_scrolled": False,
                "assets_value_usdt": "2000",
                "positions": [
                    {
                        "symbol": "BTCUSDT",
                        "pos_side": "LONG",
                        "margin_type": "ISOLATED",
                        "leverage": 50,
                        "qty": "0.2",
                        "entry_price": "60000",
                        "mark_price": "60000",
                        "margin_usdt": "240",
                        "deposit_share": "0.12",
                    },
                    {
                        "symbol": "ETHUSDT",
                        "pos_side": "LONG",
                        "margin_type": "ISOLATED",
                        "leverage": 50,
                        "qty": "2.0",
                        "entry_price": "3000",
                        "mark_price": "3000",
                        "margin_usdt": "120",
                        "deposit_share": "0.06",
                    },
                ],
                "events": [],
            }
        )
        await source.apply_master_state(p1)
        p2_scrolled_close = BridgeMasterStatePayload.model_validate(
            {
                "schema_version": 1,
                "source": "pentagonstream",
                "epoch": "ep1",
                "seq": 2,
                "sent_at_ms": 1_700_000_005_000,
                "captured_at_ms": 1_700_000_005_000,
                "stream_is_live": True,
                "is_scrolled": True,
                "position_count": 1,
                "assets_value_usdt": "2000",
                "positions": [],
                "events": [
                    {
                        "event_type": "closed",
                        "symbol": "ETHUSDT",
                        "pos_side": "LONG",
                        "occurred_at_ms": 1_700_000_005_000,
                    }
                ],
            }
        )
        await source.apply_master_state(p2_scrolled_close)
        assert PositionKey("ETHUSDT", PosSide.LONG) not in source.state.positions
        assert PositionKey("BTCUSDT", PosSide.LONG) in source.state.positions
        assert source.state.visible_keys == frozenset({PositionKey("ETHUSDT", PosSide.LONG)})
        assert {(r["symbol"], r["pos_side"]) for r in await trades.all_open()} == {
            ("BTCUSDT", "LONG")
        }

        # 2. Heartbeat mismatch (new epoch or active_positions mismatch) marks stale.
        hb = BridgeHeartbeatPayload.model_validate(
            {
                "schema_version": 1,
                "source": "pentagonstream",
                "epoch": "ep2",
                "seq": 0,
                "sent_at_ms": 1_700_000_010_000,
                "stream_is_live": False,
                "active_positions": 0,
            }
        )
        hb_res = await source.apply_heartbeat(hb)
        assert hb_res.bridge_stale is True
        assert source.is_fresh() is False
    finally:
        await db.close()

    # 3. Initial offline empty frame freezes open follower positions; offline blocks fresh opens.
    db2 = Database(tmp_path / "offline.sqlite3")
    await db2.connect()
    await db2.migrate()
    app = App(_bridge_settings(tmp_path / "offline.sqlite3"), db=db2, bridge_port=0)
    app._filters_cache = {"BTCUSDT": btc_filters()}
    fake = FakeAster(fill_price=D("60000"))
    fake.add_account("f1", D("100"))
    fake.margin_types[("f1", "BTCUSDT")] = "ISOLATED"
    fake.symbol_leverages[("f1", "BTCUSDT")] = 20
    fake.max_leverages["BTCUSDT"] = 100
    fake.positions[("f1", "BTCUSDT:LONG")] = D("0.01")
    fake.entry_prices[("f1", "BTCUSDT:LONG")] = D("60000")
    await db2.execute_write(
        "INSERT INTO accounts(id, role, label, user_address, enabled)"
        " VALUES ('f1', 'follower', 'f1', '0x0000000000000000000000000000000000000001', 1)"
    )
    await app.settings.upsert_policy(RiskPolicy(D("0.02"), 50, D("0.50"), True, True), "f1")
    await app.follower_registry.load_at_boot([FollowerRuntime("f1", fake, None)])
    try:
        assert app.bridge_source is not None
        await app.bridge_source.apply_master_state(
            BridgeMasterStatePayload.model_validate(
                {
                    "schema_version": 1,
                    "source": "pentagonstream",
                    "epoch": "ep-off",
                    "seq": 1,
                    "sent_at_ms": 1_700_000_000_000,
                    "captured_at_ms": 1_700_000_000_000,
                    "stream_is_live": False,
                    "is_scrolled": False,
                    "assets_value_usdt": "2000",
                    "positions": [],
                    "events": [],
                }
            )
        )
        await app.wait_master_deltas()
        assert fake.positions[("f1", "BTCUSDT:LONG")] == D("0.01")
        assert app._master_entry_admitted() is False

        # Transition bridge to live so entries are admitted, then verify corrupted
        # fresh-entry deposit_share > 1.0 (margin 240 > assets 150) is skipped.
        await app.bridge_source.apply_master_state(
            BridgeMasterStatePayload.model_validate(
                {
                    "schema_version": 1,
                    "source": "pentagonstream",
                    "epoch": "ep-off",
                    "seq": 2,
                    "sent_at_ms": 1_700_000_005_000,
                    "captured_at_ms": 1_700_000_005_000,
                    "stream_is_live": True,
                    "is_scrolled": False,
                    "assets_value_usdt": "2000",
                    "positions": [],
                    "events": [],
                }
            )
        )
        await app.wait_master_deltas()
        assert app._master_entry_admitted() is True

        key = PositionKey("BTCUSDT", PosSide.LONG)
        m_corrupt = MasterState(
            available_usdt=D("0"),
            equity_usdt=D("150"),
            stream_is_live=True,
            positions={
                key: PositionState(
                    key=key,
                    qty=D("0.2"),
                    entry_price=D("60000"),
                    leverage=50,
                    mark_price=D("60000"),
                    liquidation_price=D("59000"),
                    margin_type="ISOLATED",
                    isolated_margin=D("240"),
                    isolated_wallet=D("240"),
                    deposit_share=D("1.6"),
                )
            },
        )
        actual_flat = AccountState(
            account_id="f1",
            available_usdt=D("1500"),
            equity_usdt=D("1500"),
            positions={},
            symbol_leverages={"BTCUSDT": 50},
            symbol_margin_types={"BTCUSDT": "ISOLATED"},
        )
        targets, skips = await app.coordinator.targets_for(
            "f1",
            m_corrupt,
            actual_flat,
            RiskPolicy(D("0.02"), 50, D("0.05"), True, True),
            client=fake,
        )
        assert targets == []
        assert [s.reason for s in skips] == [SkipReason.INSUFFICIENT_MARGIN]
    finally:
        await app.stop()


async def test_fix4_fix5_fix6_capped_scalein_parity_budget_notional_bracket_and_mmr():
    """#146 #4, #5A/#5B/#5D, #6: capped scale-in, parity budget, Tier-2 bracket, BZUSDT MMR."""
    # Fix 4: Capped-leverage scale-in (leader 50x, follower capped 20x) scales 1:1 (0.002 -> 0.003).
    fake = FakeAster(fill_price=D("60000"))
    fake.add_account("f1", D("100"))
    fake.deduct_used_margin = True
    fake.margin_types[("f1", "BTCUSDT")] = "ISOLATED"
    fake.symbol_leverages[("f1", "BTCUSDT")] = 20
    fake.max_leverages["BTCUSDT"] = 20
    fake.positions[("f1", "BTCUSDT:LONG")] = D("0.002")
    fake.entry_prices[("f1", "BTCUSDT:LONG")] = D("60000")
    db, coord, fr, trades, basis, _c, policy = await _make_coord(fake, operator_max_leverage=20)
    try:
        await trades.open_trade("BTCUSDT", "LONG", None, direction=1)
        await basis.upsert_ref("f1", "BTCUSDT", "LONG", D("0.1"))
        key = PositionKey("BTCUSDT", PosSide.LONG)
        m_grow = MasterState(
            available_usdt=D("1420"),
            equity_usdt=D("2000"),
            positions={
                key: PositionState(
                    key=key,
                    qty=D("0.15"),
                    entry_price=D("60000"),
                    leverage=50,
                    mark_price=D("60000"),
                    liquidation_price=D("56200"),
                    margin_type="ISOLATED",
                    isolated_margin=D("580"),
                    isolated_wallet=D("580"),
                    deposit_share=D("0.29"),
                )
            },
        )
        actual = await coord.snapshot_follower(fr)
        targets, _ = await coord.targets_for("f1", m_grow, actual, policy, client=fake)
        assert targets[0].qty == D("0.003")
        assert targets[0].leverage == 20
    finally:
        await db.close()

    # Fix 6: Notional-aware Tier-2 bracket (> $400 clamps 100x -> 50x).
    class TierClient:
        async def leverage_bracket(self, _aid: str, symbol: str) -> LeverageBracketResponse:
            return LeverageBracketResponse(
                symbol=symbol,
                brackets=[
                    LeverageBracketDTO(
                        bracket=1,
                        initialLeverage=125,
                        notionalCap=D("400"),
                        notionalFloor=D("0"),
                        maintMarginRatio=D("0.0008"),
                    ),
                    LeverageBracketDTO(
                        bracket=2,
                        initialLeverage=50,
                        notionalCap=D("50000"),
                        notionalFloor=D("400"),
                        maintMarginRatio=D("0.0033"),
                    ),
                ],
            )

        async def position_risk(self, _aid: str, symbol: str | None = None):
            return []

    lm = LeverageManager(
        client_for=lambda _aid: TierClient(),
        symbols=["BTCUSDT"],
        accounts=lambda: ["f1"],
        pacing_s=0.0,
    )
    assert await lm.ensure_symbol_max_leverage("BTCUSDT") == 125
    assert lm.venue_max("BTCUSDT", notional=D("480")) == 50

    key = PositionKey("BTCUSDT", PosSide.LONG)
    master_t2 = MasterState(
        available_usdt=D("1500"),
        equity_usdt=D("2000"),
        positions={
            key: PositionState(
                key=key,
                qty=D("0.32"),
                entry_price=D("60000"),
                leverage=100,
                mark_price=D("60000"),
                liquidation_price=D("59500"),
                margin_type="ISOLATED",
                isolated_margin=D("192"),
                isolated_wallet=D("192"),
                deposit_share=D("0.096"),
            )
        },
    )
    actual_t2 = AccountState(
        account_id="f1",
        available_usdt=D("50"),
        equity_usdt=D("50"),
        positions={},
        symbol_leverages={"BTCUSDT": 50},
        symbol_margin_types={"BTCUSDT": "ISOLATED"},
    )
    ctx_t2 = TargetBuildContext(
        account_id="f1",
        master=master_t2,
        actual=actual_t2,
        policy=RiskPolicy(D("0.02"), 100, D("0.50"), True, True),
        client=None,
        master_fresh=True,
        entries_allowed=True,
        whitelist={"BTCUSDT"},
        filters_by_symbol={"BTCUSDT": btc_filters()},
        fee_buffer=D("0.001"),
        leverage=lm,
        operator_max_leverage=None,
        liquidation_buffer_pct=D("0.005"),
        max_total_risk_pct=None,
        basis=None,
        skip_record=lambda _k, _r: asyncio.sleep(0, result=None),  # type: ignore[arg-type]
        external_close_block_reason=lambda _a, _k: asyncio.sleep(0, result=None),
        own_protective_filled=lambda _a, _k: asyncio.sleep(0, result=False),
        ended_by_own_protective=lambda _a, _k: asyncio.sleep(0, result=False),
        prev_master_abs=lambda _a, _k: asyncio.sleep(0, result=None),
        sizing_mode="deposit_share",
        allow_naked_positions=True,
        allow_dynamic_symbols=True,
    )
    t2_targets, _ = await build_targets(ctx_t2)
    assert t2_targets[0].leverage == 50
    plan_t2 = build_plan(
        actual_t2,
        type("TS", (), {"account_id": "f1", "targets": t2_targets})(),
        {"BTCUSDT": btc_filters()},
        lambda _k, _s, i: f"ct-{i}",
    )
    assert all(a.kind.value != "SET_LEVERAGE" for a in plan_t2.actions)

    # Fix 5D (revised 2026-12-02): BZUSDT 1.50% MMR @ 50x where exchange liq (79.59) > SL (79.00)
    # keeps the 1:1 leg while the leader holds it (report only, no flatten, no unsafe latch).
    bz_filter = SymbolFilters("BZUSDT", D("0.01"), D("0.1"), D("0.1"), D("1000"), D("100"), D("5"))
    fake_bz = FakeAster(fill_price=D("80.00"))
    fake_bz.add_account("f1", D("100"))
    fake_bz.extra_symbols["BZUSDT"] = bz_filter
    fake_bz.symbol_prices["BZUSDT"] = D("80.00")
    fake_bz.margin_types[("f1", "BZUSDT")] = "ISOLATED"
    fake_bz.symbol_leverages[("f1", "BZUSDT")] = 50
    fake_bz.max_leverages["BZUSDT"] = 50
    orig_pr = fake_bz.position_risk

    async def bz_pr(account_id: str, symbol: str | None = None):
        rows = await orig_pr(account_id, symbol=symbol)
        for r in rows:
            if r.symbol == "BZUSDT" and r.position_amt > 0:
                r.liquidation_price = D("79.59")
        return rows

    fake_bz.position_risk = bz_pr  # type: ignore[method-assign]
    db_bz, coord_bz, fr_bz, trades_bz, _bbz, _cbz, _pbz = await _make_coord(
        fake_bz, extra_filters={"BZUSDT": bz_filter}, allow_naked_positions=False
    )
    try:
        await trades_bz.open_trade("BZUSDT", "LONG", None, direction=1)
        bz_key = PositionKey("BZUSDT", PosSide.LONG)
        m_bz = MasterState(
            available_usdt=D("1800"),
            equity_usdt=D("2000"),
            positions={
                bz_key: PositionState(
                    key=bz_key,
                    qty=D("20"),
                    entry_price=D("80.00"),
                    leverage=50,
                    mark_price=D("80.00"),
                    liquidation_price=D("78.79"),
                    stop=ProtectiveOrder(
                        "bz-sl", 1, "STOP_MARKET", Side.SELL, D("79.00"), False, True, "MARK_PRICE"
                    ),
                    margin_type="ISOLATED",
                    isolated_margin=D("32"),
                    isolated_wallet=D("32"),
                    deposit_share=D("0.016"),
                )
            },
        )
        await coord_bz.recompute_follower(fr_bz, MasterDelta(frozenset({"BZUSDT"}), m_bz))
        assert fake_bz.positions.get(("f1", "BZUSDT:LONG"), D(0)) > D(0)
        assert not coord_bz._unsafe_entry_latches
    finally:
        await db_bz.close()


async def test_fix7_confirm_reentry_rejected_when_bridge_stale(tmp_path):
    """#146 #7: confirm_reentry fails closed on stale bridge without clearing latch."""
    now_mono = [1000.0]
    wall_ms = [int(datetime.now(UTC).timestamp() * 1000)]
    db = Database(tmp_path / "reentry_stale.sqlite3")
    await db.connect()
    await db.migrate()
    app = App(
        _bridge_settings(tmp_path / "reentry_stale.sqlite3"),
        db=db,
        bridge_port=0,
        bridge_clock=lambda: now_mono[0],
    )
    app._filters_cache = {"BTCUSDT": btc_filters()}
    assert app.bridge_source is not None
    app.bridge_source._wall_clock_ms = lambda: wall_ms[0]
    fake = FakeAster(fill_price=D("60000"))
    fake.add_account("f1", D("100"))
    fake.margin_types[("f1", "BTCUSDT")] = "ISOLATED"
    fake.symbol_leverages[("f1", "BTCUSDT")] = 20
    fake.max_leverages["BTCUSDT"] = 100
    await db.execute_write(
        "INSERT INTO accounts(id, role, label, user_address, enabled)"
        " VALUES ('f1', 'follower', 'f1', '0x0000000000000000000000000000000000000001', 1)"
    )
    await TelegramUserRepo(db).upsert(1001, 1001, role="USER", account_id="f1")
    await app.settings.upsert_policy(RiskPolicy(D("0.02"), 50, D("0.50"), True, True), "f1")
    await app.follower_registry.load_at_boot([FollowerRuntime("f1", fake, None)])
    comp = build_stage2_composition(app)
    try:
        p1 = BridgeMasterStatePayload.model_validate(
            {
                "schema_version": 1,
                "source": "pentagonstream",
                "epoch": "ep1",
                "seq": 1,
                "sent_at_ms": wall_ms[0],
                "captured_at_ms": wall_ms[0],
                "stream_is_live": True,
                "is_scrolled": False,
                "assets_value_usdt": "2000",
                "positions": [
                    {
                        "symbol": "BTCUSDT",
                        "pos_side": "LONG",
                        "margin_type": "ISOLATED",
                        "leverage": 20,
                        "qty": "0.2",
                        "entry_price": "60000",
                        "mark_price": "60000",
                        "margin_usdt": "600",
                        "deposit_share": "0.30",
                        "sl_price": "59000",
                    }
                ],
                "events": [],
            }
        )
        await app.bridge_source.apply_master_state(p1)
        await app.wait_master_deltas()
        fake.trigger_stop_fill("f1")
        await app.reconcile_follower("f1", reason="sl")
        prompts = await app.reentry_prompts.pending_for_account("f1")
        assert len(prompts) == 1
        token = prompts[0].token

        now_mono[0] += 120.0
        await app._check_bridge_health()
        assert app.ready is False
        with pytest.raises(ServiceUnavailableError):
            await comp.application.confirm_reentry(1001, token)

        row = await app.basis.get("f1", "BTCUSDT", "LONG")
        assert row is not None and int(row["own_protective_filled"]) == 1
        prompt = await app.reentry_prompts.get(token)
        assert prompt is not None and prompt.status == "PENDING"
    finally:
        await app.stop()


async def test_fix8_immediate_post_open_manual_close_and_mainnet_multi_assets_preflight():
    """#146 #8 & #9: immediate manual close latches block; multiAssetsMargin=True blocks boot."""
    fake = FakeAster(fill_price=D("60000"))
    fake.add_account("f1", D("100"))
    fake.margin_types[("f1", "BTCUSDT")] = "ISOLATED"
    fake.symbol_leverages[("f1", "BTCUSDT")] = 20
    fake.max_leverages["BTCUSDT"] = 100
    db, coord, fr, trades, basis, _c, _p = await _make_coord(fake)
    try:
        await trades.open_trade("BTCUSDT", "LONG", None, direction=1)
        key = PositionKey("BTCUSDT", PosSide.LONG)
        master = MasterState(
            available_usdt=D("1400"),
            equity_usdt=D("2000"),
            positions={
                key: PositionState(
                    key=key,
                    qty=D("0.2"),
                    entry_price=D("60000"),
                    leverage=20,
                    mark_price=D("60000"),
                    liquidation_price=D("57000"),
                    margin_type="ISOLATED",
                    isolated_margin=D("600"),
                    isolated_wallet=D("600"),
                    deposit_share=D("0.30"),
                )
            },
        )
        orig_pr = fake.position_risk
        closed_once = False

        async def racing_pr(account_id: str, symbol: str | None = None):
            nonlocal closed_once
            rows = await orig_pr(account_id, symbol=symbol)
            if not closed_once and fake.positions.get(("f1", "BTCUSDT:LONG"), D(0)) != 0:
                fake.positions.pop(("f1", "BTCUSDT:LONG"), None)
                fake.entry_prices.pop(("f1", "BTCUSDT:LONG"), None)
                closed_once = True
                return await orig_pr(account_id, symbol=symbol)
            return rows

        fake.position_risk = racing_pr  # type: ignore[method-assign]
        await coord.recompute_follower(fr, MasterDelta(frozenset({"BTCUSDT"}), master))
        fake.position_risk = orig_pr  # type: ignore[method-assign]
        row = await basis.get("f1", "BTCUSDT", "LONG")
        assert row is not None and int(row["external_close_blocked"]) == 1

        # Sweep 2 MUST NOT re-open the manually closed position!
        await coord.recompute_follower(fr, MasterDelta(frozenset({"BTCUSDT"}), master))
        assert fake.positions.get(("f1", "BTCUSDT:LONG"), D(0)) == D(0)
    finally:
        await db.close()

    # #146 #9: Mainnet preflight blocks when multiAssetsMargin=True and passes when False.
    acct = Account.create()
    now_ms = int(time.time() * 1000)

    class _Reads:
        def __init__(self, multi_assets: bool) -> None:
            self.multi_assets = multi_assets
            self.called = False

        async def server_time(self) -> int:
            return now_ms

        async def agent(self, _aid: str) -> AgentDTO:
            return AgentDTO(
                agentAddress=acct.address,
                agentName="pentagonraz",
                expired=now_ms + 30 * 86400 * 1000,
                ipWhitelist="1.2.3.4",
                canRead=True,
                canSpotTrade=False,
                canPerpTrade=True,
                canWithdraw=False,
            )

        async def builder(self, _aid: str):
            return []

        async def get_position_mode(self, _aid: str) -> bool:
            return True

        async def get_multi_assets_mode(self, _aid: str) -> bool:
            self.called = True
            return self.multi_assets

        async def balance(self, _aid: str):
            return [
                BalanceDTO(
                    asset="USDT",
                    balance=D("25"),
                    crossWalletBalance=D("25"),
                    crossUnPnl=D("0"),
                    availableBalance=D("25"),
                    maxWithdrawAmount=D("25"),
                )
            ]

        async def position_risk(self, _aid: str, symbol: str | None = None):
            return []

        async def open_orders(self, _aid: str, symbol: str | None = None):
            return []

        async def exchange_info(self, force: bool = False) -> ExchangeInfo:
            return ExchangeInfo(
                symbols=[
                    SymbolInfoDTO(
                        symbol="BTCUSDT",
                        status="TRADING",
                        contractType="PERPETUAL",
                        filters=[
                            SymbolFilterDTO(filterType="PRICE_FILTER", tickSize=D("0.1")),
                            SymbolFilterDTO(
                                filterType="LOT_SIZE",
                                minQty=D("0.001"),
                                maxQty=D("1000"),
                                stepSize=D("0.001"),
                            ),
                            SymbolFilterDTO(filterType="MIN_NOTIONAL", notional=D("5")),
                        ],
                    )
                ]
            )

        async def leverage_bracket(self, _aid: str, symbol: str) -> LeverageBracketResponse:
            return LeverageBracketResponse(
                symbol=symbol, brackets=[LeverageBracketDTO(bracket=1, initialLeverage=100)]
            )

    class _EmptyCommands:
        async def in_flight(self):
            return []

    cfg = Settings(
        _env_file=None,
        encryption_key=ENC_KEY,
        allow_mainnet=True,
        rest_base_url="https://fapi.asterdex.com",
        ws_user_base="wss://fstream.asterdex.com/ws",
        trading_chain_id=1666,
        position_mode="HEDGE",
        master_source="signal_bridge",
        sizing_mode="deposit_share",
        symbol_whitelist=["*"],
        allow_dynamic_symbols=True,
        aster_egress_ips=["1.2.3.4"],
        require_agent_ip_whitelist=True,
        telegram_notifications_enabled=False,
    )
    reads_bad = _Reads(multi_assets=True)
    rep_bad = await run_mainnet_preflight(
        profile=cfg.network_profile,
        settings=cfg,
        reads=reads_bad,
        commands=_EmptyCommands(),
        account_id="f1",
        expected_signer_address=acct.address,
        user_address=acct.address,
        agent_config=DirectOnboardingConfig.from_profile(
            cfg.network_profile,
            expected_egress_ips=("1.2.3.4",),
            require_agent_ip_whitelist=True,
            expected_position_mode="HEDGE",
        ),
        now_ms=lambda: now_ms,
    )
    assert reads_bad.called is True
    assert rep_bad.blocked is True
    assert "multi_assets_mode" in rep_bad.blocked_names()

    reads_ok = _Reads(multi_assets=False)
    rep_ok = await run_mainnet_preflight(
        profile=cfg.network_profile,
        settings=cfg,
        reads=reads_ok,
        commands=_EmptyCommands(),
        account_id="f1",
        expected_signer_address=acct.address,
        user_address=acct.address,
        agent_config=DirectOnboardingConfig.from_profile(
            cfg.network_profile,
            expected_egress_ips=("1.2.3.4",),
            require_agent_ip_whitelist=True,
            expected_position_mode="HEDGE",
        ),
        now_ms=lambda: now_ms,
    )
    assert rep_ok.ready is True and rep_ok.blocked is False


async def test_fix9_protection_history_preserves_place_stop_across_cancels():
    """#146 #10: canceling a replaced stop never erases its PLACE_STOP row."""
    db = Database(Path(":memory:"))
    await db.connect()
    await db.migrate()
    await db.execute_write(
        "INSERT INTO accounts(id, role, label, user_address, enabled)"
        " VALUES ('f1', 'follower', 'f1', '0x0000000000000000000000000000000000000001', 1)"
    )
    history = HistoryRepository(db)
    commands = CommandRepo(db)
    scope = HistoryScope("f1", "testnet")
    try:
        for idx, (oid, coid, price, ts) in enumerate(
            (
                (100, "ct-s0", "60300", 1000),
                (101, "ct-s1", "59100", 2000),
                (102, "ct-s2", "58800", 3000),
                (103, "ct-s3", "58200", 4000),
            )
        ):
            await commands.insert(
                f"k-p{idx}",
                "f1",
                1,
                "PLACE_STOP",
                f'{{"closePosition":"true","positionSide":"LONG","side":"SELL",'
                f'"stopPrice":"{price}","symbol":"BTCUSDT","type":"STOP_MARKET",'
                f'"workingType":"MARK_PRICE"}}',
                1,
                coid,
            )
            await commands.set_status(f"k-p{idx}", "CONFIRMED", client_order_id=coid)
            await history.observe_order(
                scope,
                OrderDTO(
                    orderId=oid,
                    clientOrderId=coid,
                    symbol="BTCUSDT",
                    side=Side.SELL,
                    type="STOP_MARKET",
                    status="NEW",
                    origQty=D(0),
                    executedQty=D(0),
                    avgPrice=D(0),
                    price=D(0),
                    stopPrice=D(price),
                    reduceOnly=True,
                    closePosition=True,
                    positionSide=PosSide.LONG,
                    workingType="MARK_PRICE",
                    timeInForce="GTC",
                    updateTime=ts,
                ),
                kind="PLACE_STOP",
                command_key=f"k-p{idx}",
                observed_at=ts,
            )
            if idx > 0:
                prev_oid = oid - 1
                prev_coid = f"ct-s{idx - 1}"
                await commands.insert(
                    f"k-c{idx - 1}",
                    "f1",
                    1,
                    "CANCEL_ORDER",
                    f'{{"origClientOrderId":"{prev_coid}","symbol":"BTCUSDT"}}',
                    2,
                    None,
                )
                await commands.set_status(f"k-c{idx - 1}", "CONFIRMED")
                await history.observe_order(
                    scope,
                    OrderDTO(
                        orderId=prev_oid,
                        clientOrderId=prev_coid,
                        symbol="BTCUSDT",
                        side=Side.SELL,
                        type="STOP_MARKET",
                        status="CANCELED",
                        origQty=D(0),
                        executedQty=D(0),
                        avgPrice=D(0),
                        price=D(0),
                        stopPrice=D(0),
                        reduceOnly=True,
                        closePosition=True,
                        positionSide=PosSide.LONG,
                        workingType="MARK_PRICE",
                        timeInForce="GTC",
                        updateTime=ts + 50,
                    ),
                    kind="CANCEL_ORDER",
                    command_key=f"k-c{idx - 1}",
                    observed_at=ts + 50,
                )

        baseline, facts = await load_protection_facts(history, commands, scope, "BTCUSDT", 0, 5000)
        drafts = protection_events(
            "BTCUSDT", baseline, facts, recorded_at=5000, notify_eligible=True
        )
        assert [(d.kind, d.facts.get("old_price"), d.facts.get("new_price")) for d in drafts] == [
            ("PROTECTION_SET", None, "60300"),
            ("PROTECTION_CHANGED", "60300", "59100"),
            ("PROTECTION_CHANGED", "59100", "58800"),
            ("PROTECTION_CHANGED", "58800", "58200"),
        ]
    finally:
        await db.close()
