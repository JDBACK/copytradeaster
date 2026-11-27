"""Unit tests for 1:1 Deposit Share sizing, PR #2 config guards, models, and margin API."""

from __future__ import annotations

from decimal import Decimal as D
from types import SimpleNamespace

import httpx
import pytest
import respx
from pydantic import ValidationError

from copytradeaster.aster.rate_limits import RateLimits
from copytradeaster.aster.shadow import ShadowExchange
from copytradeaster.aster.trading_api import AsterClient, AsterError, PlaceOrderRequest
from copytradeaster.config import Settings
from copytradeaster.domain.models import (
    ActionKind,
    ExecutionAction,
    PositionKey,
    PositionState,
    PosSide,
    Side,
    SkipReason,
    SymbolFilters,
    TargetPosition,
)
from copytradeaster.master.projector import MasterState
from copytradeaster.notifications.formatter import format_confirmed_action
from copytradeaster.risk.engine import (
    DEFAULT_DEPOSIT_SHARE_MARGIN_CAP,
    deposit_share_quantity,
    deposit_share_scale_in_delta,
    effective_deposit_share_leverage,
)
from copytradeaster.trading.snapshot_reader import read_follower_snapshot
from tests.integration.fake_aster import FakeAster
from tests.unit.aster.conftest import FakeIdentities, FakeKeys, FakeNonces

VALID_KEY = "22" * 32
BASE = "https://fapi.test"


def _filters(
    symbol: str = "BTCUSDT",
    step: str = "0.001",
    tick: str = "0.1",
    min_qty: str = "0.001",
    max_qty: str = "1000",
    market_max_qty: str = "120",
    min_notional: str = "5",
) -> SymbolFilters:
    return SymbolFilters(
        symbol=symbol,
        tick_size=D(tick),
        step_size=D(step),
        min_qty=D(min_qty),
        max_qty=D(max_qty),
        market_max_qty=D(market_max_qty),
        min_notional=D(min_notional),
    )


def _base_testnet(**overrides) -> dict:
    data = {
        "_env_file": None,
        "encryption_key": VALID_KEY,
        "rest_base_url": "https://fapi.asterdex-testnet.com",
        "ws_user_base": "wss://fstream.asterdex-testnet.com/ws",
        "trading_chain_id": 714,
        "allow_mainnet": False,
    }
    data.update(overrides)
    return data


def _aster_client(*, dry_run: bool = False) -> AsterClient:
    return AsterClient(
        http=httpx.AsyncClient(),
        base_url=BASE,
        limiter=RateLimits(10**9, 10**9, 10**9),
        identities=FakeIdentities(),
        keys=FakeKeys(),
        nonces=FakeNonces(),
        dry_run=dry_run,
    )


class TestDepositShareSizingMath:
    def test_uses_total_equity_not_available_preventing_post_fill_shrink(self):
        """Position #2 sized with available=750, equity=1000 still allocates 250 USDT margin."""
        flt = _filters(symbol="XAUUSDT", step="0.01", min_qty="0.01")
        # equity=1000, available=750 (250 already locked in trade #1), share=0.25, 20x, price=2500
        # target_margin = 1000 * 0.25 = 250 (NOT 750 * 0.25 = 187.5!)
        # target_notional = 250 * 20 = 5000 => qty = 5000 / 2500 = 2.00
        decision = deposit_share_quantity(
            follower_equity_usdt=D("1000"),
            follower_available_usdt=D("750"),
            deposit_share=D("0.25"),
            reference_price=D("2500"),
            desired_leverage=20,
            filters=flt,
        )
        assert decision.reason is None
        assert decision.qty == D("2.00")

    def test_caps_new_margin_at_available_times_margin_cap_for_all_in(self):
        """100% Boost all-in caps at 95% of available so fees never trigger -2019."""
        flt = _filters(symbol="BTCUSDT", step="0.001", min_qty="0.001")
        # equity=1000, available=1000, share=1.0, cap=0.95 -> capped_margin=950
        # 50x at price 100000 -> notional=47500 -> qty=0.475
        decision = deposit_share_quantity(
            follower_equity_usdt=D("1000"),
            follower_available_usdt=D("1000"),
            deposit_share=D("1.0"),
            reference_price=D("100000"),
            desired_leverage=50,
            filters=flt,
            margin_cap=DEFAULT_DEPOSIT_SHARE_MARGIN_CAP,
        )
        assert decision.reason is None
        assert decision.qty == D("0.475")

    def test_leverage_clamping_to_venue_max_preserves_exact_deposit_share(self):
        """BZUSDT 50x leader clamped to 25x AsterDex max keeps 200 USDT margin (20% share)."""
        flt = _filters(symbol="BZUSDT", step="0.1", min_qty="0.1")
        assert effective_deposit_share_leverage(50, venue_max_leverage=25) == 25
        assert (
            effective_deposit_share_leverage(50, venue_max_leverage=25, operator_max_leverage=20)
            == 20
        )
        # equity=1000, share=0.20 -> target_margin=200; actual_lev=min(50, 25)=25
        # notional = 200 * 25 = 5000; price=80 -> qty = 62.5
        decision = deposit_share_quantity(
            follower_equity_usdt=D("1000"),
            follower_available_usdt=D("1000"),
            deposit_share=D("0.20"),
            reference_price=D("80"),
            desired_leverage=50,
            filters=flt,
            venue_max_leverage=25,
        )
        assert decision.reason is None
        assert decision.qty == D("62.5")
        # Actual margin required = 62.5 * 80 / 25 = 200.00 USDT == exact 20% Deposit Share!
        assert decision.qty * D("80") / D("25") == D("200")

    def test_scale_in_respects_existing_margin_and_caps_incremental_spend(self):
        flt = _filters(symbol="CLUSDT", step="0.1", min_qty="0.1")
        # equity=1000, existing=250, available=100 (cap 95 -> max_total=345)
        # leader grows share to 0.50 (wants 500), capped to 345 at 10x, price=100 -> qty=34.5
        decision = deposit_share_quantity(
            follower_equity_usdt=D("1000"),
            follower_available_usdt=D("100"),
            deposit_share=D("0.50"),
            reference_price=D("100"),
            desired_leverage=10,
            filters=flt,
            existing_margin_usdt=D("250"),
        )
        assert decision.reason is None
        assert decision.qty == D("34.5")

    def test_floors_to_step_and_checks_min_qty_min_notional_and_max_qty(self):
        # Floor to step: 100 * 0.1 * 10 / 33 = 3.0303... -> 3.0
        flt = _filters(step="0.5", min_qty="0.5", min_notional="5", market_max_qty="10")
        ok = deposit_share_quantity(D("100"), D("100"), D("0.1"), D("33"), 10, flt)
        assert ok.qty == D("3.0")

        # Below min_qty (un-capped)
        tiny = deposit_share_quantity(D("10"), D("10"), D("0.01"), D("1000"), 10, flt)
        assert tiny.reason == SkipReason.BELOW_MIN_QTY

        # Below min_notional (un-capped)
        high_min = _filters(step="0.1", min_qty="0.1", min_notional="500")
        small_notional = deposit_share_quantity(D("100"), D("100"), D("0.1"), D("100"), 2, high_min)
        assert small_notional.reason == SkipReason.BELOW_MIN_NOTIONAL

        # Insufficient margin when available == 0 on fresh open
        no_avail = deposit_share_quantity(D("1000"), D("0"), D("0.25"), D("100"), 10, flt)
        assert no_avail.reason == SkipReason.INSUFFICIENT_MARGIN

        # Clamped to market_max_qty
        huge = deposit_share_quantity(D("100000"), D("100000"), D("0.5"), D("100"), 20, flt)
        assert huge.reason is None
        assert huge.qty == D("10.0")

    def test_scale_in_delta_strictly_incremental_after_topup_and_price_drop(self):
        """Regression #3: incremental scale-in never re-leverages topped-up collateral
        or exceeds available * margin_cap on a price drop."""
        btc = _filters(symbol="BTCUSDT", step="0.001", min_qty="0.001")

        # Case 1: follower holds 0.125 BTC @ 100k (50x), topped up to 400 wallet, avail=50.
        # Leader scales in +10% (share 0.40 -> 0.425): wanted_delta_margin = 25 <= 47.5 -> +0.012
        d1 = deposit_share_scale_in_delta(
            follower_equity_usdt=D("1000"),
            follower_available_usdt=D("50"),
            deposit_share=D("0.425"),
            reference_price=D("100000"),
            desired_leverage=50,
            filters=btc,
            current_qty_abs=D("0.125"),
            existing_collateral_usdt=D("400"),
        )
        assert d1.reason is None
        assert d1.qty == D("0.012")
        assert d1.qty * D("100000") / D("50") <= D("50") * D("0.95")

        # Case 2: price dropped 100k -> 90k with available=0 -> MUST return INSUFFICIENT_MARGIN
        d2 = deposit_share_scale_in_delta(
            follower_equity_usdt=D("1000"),
            follower_available_usdt=D("0"),
            deposit_share=D("0.30"),
            reference_price=D("90000"),
            desired_leverage=50,
            filters=btc,
            current_qty_abs=D("0.125"),
            existing_collateral_usdt=D("250"),
        )
        assert d2.qty is None
        assert d2.reason == SkipReason.INSUFFICIENT_MARGIN


class TestConfigAndModelExtensions:
    def test_defaults_preserve_existing_stop_risk_behavior(self):
        cfg = Settings(**_base_testnet())
        assert cfg.master_source == "aster_ws"
        assert cfg.sizing_mode == "stop_risk"
        assert cfg.allow_naked_positions is False
        assert cfg.allow_dynamic_symbols is False
        assert cfg.dynamic_symbols_enabled is False
        assert cfg.deposit_share_margin_cap == D("0.95")
        assert cfg.margin_sync_min_delta_usdt == D("1.0")
        assert cfg.bridge_enabled is False
        assert cfg.bridge_bind_host == "127.0.0.1"
        assert cfg.bridge_port == 8091
        assert cfg.bridge_token is None
        assert cfg.bridge_stale_seconds == 45
        assert cfg.reentry_prompt_enabled is False

    @pytest.mark.parametrize(
        "overrides",
        [
            {"master_source": "unknown"},
            {"sizing_mode": "martingale"},
            {"deposit_share_margin_cap": D("0")},
            {"deposit_share_margin_cap": D("1.01")},
            {"margin_sync_min_delta_usdt": D("0")},
            {"margin_sync_min_delta_usdt": D("-1")},
            {"bridge_enabled": True, "bridge_token": None},
            {"bridge_enabled": True, "bridge_token": "   "},
            {"bridge_stale_seconds": 0},
            {"bridge_port": 0},
            {"bridge_port": 70000},
        ],
    )
    def test_invalid_pr2_settings_rejected(self, overrides):
        with pytest.raises(ValidationError):
            Settings(**_base_testnet(**overrides))

    def test_valid_boost_and_bridge_settings_and_redaction(self):
        cfg = Settings(
            **_base_testnet(
                master_source="SIGNAL_BRIDGE",
                sizing_mode="DEPOSIT_SHARE",
                allow_naked_positions=True,
                allow_dynamic_symbols=True,
                symbol_whitelist=[],
                deposit_share_margin_cap=D("0.95"),
                margin_sync_min_delta_usdt=D("2.5"),
                bridge_enabled=True,
                bridge_bind_host="0.0.0.0",
                bridge_port=8095,
                bridge_token="super-secret-bridge-token",
                bridge_stale_seconds=30,
                reentry_prompt_enabled=True,
            )
        )
        assert cfg.master_source == "signal_bridge"
        assert cfg.sizing_mode == "deposit_share"
        assert cfg.dynamic_symbols_enabled is True
        assert cfg.bridge_token_value() == "super-secret-bridge-token"
        dumped = cfg.redacted_dump()
        assert dumped["bridge_token"] == "***"
        assert "super-secret-bridge-token" not in repr(dumped)

        wildcard = Settings(**_base_testnet(symbol_whitelist=["*"]))
        assert wildcard.dynamic_symbols_enabled is True

    def test_models_decimal_strict_and_master_state_snapshot_copy(self):
        key = PositionKey("CLUSDT", PosSide.LONG)
        with pytest.raises(TypeError, match="float is forbidden"):
            PositionState(
                key=key,
                qty="1",
                entry_price="70",
                leverage=20,
                mark_price="70",
                liquidation_price="66",
                deposit_share=0.25,  # type: ignore[arg-type]
            )
        with pytest.raises(TypeError, match="float is forbidden"):
            TargetPosition(
                key=key,
                qty="1",
                stop_price=None,
                tp_price=None,
                leverage=20,
                target_isolated_margin=100.5,  # type: ignore[arg-type]
            )

        pos = PositionState(
            key=key,
            qty="10",
            entry_price="70",
            leverage=20,
            mark_price="71",
            liquidation_price="66",
            margin_type="ISOLATED",
            isolated_margin="35",
            deposit_share="0.35",
        )
        ms = MasterState(
            available_usdt=D("65"),
            positions={key: pos},
            equity_usdt=D("100"),
            is_scrolled=True,
            visible_keys=frozenset({key}),
        )
        copied = ms.snapshot_copy()
        assert copied.equity_usdt == D("100")
        assert copied.is_scrolled is True
        assert copied.visible_keys == frozenset({key})
        assert copied.positions[key].deposit_share == D("0.35")
        assert copied.positions[key] is not pos


class TestMarginAdjustAdaptersAndEquitySnapshot:
    @respx.mock
    async def test_aster_client_modify_position_margin_wire_and_errors(self):
        route = respx.post(f"{BASE}/fapi/v3/positionMargin").respond(
            json={"amount": 50.0, "code": 200, "msg": "Successfully modify position margin."}
        )
        client = _aster_client()

        resp_add = await client.modify_position_margin(
            "copyc1", "CLUSDT", D("50.25"), add=True, position_side="LONG"
        )
        assert resp_add["code"] == 200
        params_add = dict(route.calls[0].request.url.params)
        assert params_add["symbol"] == "CLUSDT"
        assert params_add["amount"] == "50.25"
        assert params_add["type"] == "1"
        assert params_add["positionSide"] == "LONG"

        await client.modify_position_margin("copyc1", "BTCUSDT", D("25"), add=False)
        params_sub = dict(route.calls[1].request.url.params)
        assert params_sub["type"] == "2"
        assert "positionSide" not in params_sub

        # Idempotent -4046 returns noop dict without raising
        respx.post(f"{BASE}/fapi/v3/positionMargin").respond(
            json={"code": -4046, "msg": "No need to change."}
        )
        noop = await client.modify_position_margin("copyc1", "BTCUSDT", D("10"), add=True)
        assert noop["noop"] is True

        # Insufficient balance raises typed AsterError
        respx.post(f"{BASE}/fapi/v3/positionMargin").respond(
            json={"code": -4050, "msg": "Cross balance insufficient."}
        )
        with pytest.raises(AsterError) as exc:
            await client.modify_position_margin("copyc1", "BTCUSDT", D("99999"), add=True)
        assert exc.value.code == -4050

        with pytest.raises(TypeError):
            await client.modify_position_margin("copyc1", "BTCUSDT", 10.5, add=True)  # type: ignore[arg-type]
        with pytest.raises(ValueError):
            await client.modify_position_margin("copyc1", "BTCUSDT", D("0"), add=True)

        dry = _aster_client(dry_run=True)
        dry_resp = await dry.modify_position_margin("copyc1", "BTCUSDT", D("10"), add=True)
        assert dry_resp["msg"] == "DRY_RUN"

    async def test_shadow_and_fake_aster_modify_position_margin_roundtrip(self):
        shadow = ShadowExchange(hedge=True, initial_balance=D("1000"), fill_price=D("100"))
        shadow.add_account("c1", D("1000"))
        await shadow.set_margin_type("c1", "BTCUSDT", "ISOLATED")
        await shadow.set_leverage("c1", "BTCUSDT", 10)
        await shadow.place_order(
            "c1",
            PlaceOrderRequest(
                symbol="BTCUSDT",
                side=Side.BUY,
                type="MARKET",
                quantity=D("10"),
                position_side=PosSide.LONG,
                new_client_order_id="ct-open",
            ),
        )
        # Initial isolated margin = 10 * 100 / 10 = 100
        await shadow.modify_position_margin(
            "c1", "BTCUSDT", D("50"), add=True, position_side="LONG"
        )
        rows = await shadow.position_risk("c1", "BTCUSDT")
        assert rows[0].isolated_margin == D("150")
        bal = await shadow.balance("c1")
        assert bal[0].balance == D("1000")
        assert bal[0].available_balance == D("950")

        await shadow.modify_position_margin(
            "c1", "BTCUSDT", D("20"), add=False, position_side="LONG"
        )
        rows = await shadow.position_risk("c1", "BTCUSDT")
        assert rows[0].isolated_margin == D("130")

        with pytest.raises(AsterError) as exc:
            await shadow.modify_position_margin(
                "c1", "BTCUSDT", D("500"), add=False, position_side="LONG"
            )
        assert exc.value.code == -4051

        fake = FakeAster(fill_price=D("100"))
        fake.add_account("c1", D("1000"))
        fake.deduct_used_margin = True
        await fake.set_margin_type("c1", "BTCUSDT", "ISOLATED")
        await fake.set_leverage("c1", "BTCUSDT", 10)
        await fake.place_order(
            "c1",
            PlaceOrderRequest(
                symbol="BTCUSDT",
                side=Side.BUY,
                type="MARKET",
                quantity=D("10"),
                position_side=PosSide.BOTH,
                new_client_order_id="ct-fake-open",
            ),
        )
        await fake.modify_position_margin("c1", "BTCUSDT", D("75"), add=True)
        fake_rows = await fake.position_risk("c1", "BTCUSDT")
        assert fake_rows[0].isolated_margin == D("175")
        fake_bal = await fake.balance("c1")
        assert fake_bal[0].balance == D("1000")
        assert fake_bal[0].available_balance == D("825")

    async def test_snapshot_reader_includes_isolated_unrealized_pnl_in_equity(self):
        class IsolatedPnlClient:
            async def balance(self, account_id: str):
                del account_id
                return [
                    SimpleNamespace(
                        asset="USDT",
                        balance=D("1000"),
                        cross_un_pnl=D("10"),
                        available_balance=D("750"),
                    )
                ]

            async def position_risk(self, account_id: str, symbol: str | None = None):
                del account_id, symbol
                return [
                    SimpleNamespace(
                        symbol="BTCUSDT",
                        position_amt=D("0.1"),
                        entry_price=D("60000"),
                        mark_price=D("60500"),
                        leverage=20,
                        liquidation_price=D("57500"),
                        margin_type="isolated",
                        isolated_margin=D("300"),
                        position_side=PosSide.BOTH,
                        un_realized_profit=D("50"),
                    )
                ]

            async def open_orders(self, account_id: str, symbol: str | None = None):
                del account_id, symbol
                return []

        state = await read_follower_snapshot(
            "copyc1",
            IsolatedPnlClient(),  # type: ignore[arg-type]
            snapshot_scope=None,
            leverage=None,
            snapshot_observer=None,
        )
        assert state.available_usdt == D("750")
        assert state.equity_usdt == D("1060")

    def test_formatter_renders_adjust_margin(self):
        action = ExecutionAction(
            kind=ActionKind.ADJUST_MARGIN,
            symbol="CLUSDT",
            payload={"symbol": "CLUSDT", "amount": "150", "type": "1", "positionSide": "LONG"},
            client_order_id=None,
            replaces_client_order_id=None,
            priority=1,
            position_side=PosSide.LONG,
        )
        text = format_confirmed_action(action)
        assert "CLUSDT (LONG)" in text
        assert "+150 USDT" in text
