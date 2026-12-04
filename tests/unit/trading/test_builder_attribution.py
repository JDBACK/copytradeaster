"""P2.7 Builder attribution regressions: payload, routing, permissions, and timeInForce."""

from __future__ import annotations

from decimal import Decimal

import pytest

from copytradeaster.aster.trading_api import PlaceOrderRequest
from copytradeaster.domain.models import Side
from copytradeaster.trading.builder_attribution import AttributionKind
from tests.unit.trading._helpers import (
    BUILDER_A,
    BUILDER_B,
    CONFIG_FEE,
    NOW_MS,
    PAST_MS,
    SIGNER_A,
    SIGNER_B,
    builder_provider,
    builder_row,
    direct_row,
    valid_validation,
)

VALID = AttributionKind.BUILDER_VALID
UNAVAIL = AttributionKind.BUILDER_UNAVAILABLE


def _req(otype: str = "MARKET", side: Side = Side.BUY, **kw) -> PlaceOrderRequest:
    return PlaceOrderRequest(symbol=kw.pop("symbol", "BTCUSDT"), side=side, type=otype, **kw)


async def _resolve(aid="a", *, row=None, val=None, signer=SIGNER_A, **kw):
    rows = {aid: builder_row() if row is None else row}
    vals = {aid: valid_validation(signer) if val is None else val} if val is not False else {}
    return await builder_provider(rows, vals, {aid: signer}, **kw).resolve(aid)


class TestAsterPayload:
    def test_direct_has_no_builder_fields(self):
        params = _req().to_params()
        assert "builder" not in params and "feeRate" not in params

    def test_valid_builder_market(self):
        params = _req(builder=BUILDER_A, fee_rate=Decimal("0.0001")).to_params()
        assert params["builder"] == BUILDER_A and params["feeRate"] == "0.0001"

    def test_valid_builder_stop_and_tp(self):
        bkw = {"builder": BUILDER_A, "fee_rate": Decimal("0.0001"), "working_type": "MARK_PRICE"}
        sp = _req("STOP_MARKET", Side.SELL, stop_price=Decimal("64000"), **bkw).to_params()
        tp = _req("TAKE_PROFIT_MARKET", Side.SELL, stop_price=Decimal("66000"), **bkw).to_params()
        assert (
            sp["feeRate"] == "0.0001" and sp["builder"] == BUILDER_A and tp["feeRate"] == "0.0001"
        )

    def test_limit_stop_tp_flavors_keep_builder(self):
        bkw = {
            "quantity": Decimal("0.05"),
            "builder": BUILDER_A,
            "fee_rate": Decimal("0.0001"),
            "working_type": "MARK_PRICE",
        }
        p1 = _req(
            "STOP", Side.SELL, price=Decimal("63900"), stop_price=Decimal("64000"), **bkw
        ).to_params()
        p2 = _req(
            "TAKE_PROFIT", Side.SELL, price=Decimal("66100"), stop_price=Decimal("66000"), **bkw
        ).to_params()
        assert p1["builder"] == BUILDER_A and p1["price"] == "63900" and p2["builder"] == BUILDER_A

    def test_pair_invariant(self):
        with pytest.raises(ValueError):
            _req(symbol="X", builder=BUILDER_A)
        with pytest.raises(ValueError):
            _req(symbol="X", fee_rate=Decimal("0.0001"))

    def test_negative_nan_infinity_rejected(self):
        for bad in (Decimal("-0.0001"), Decimal("NaN"), Decimal("Infinity")):
            with pytest.raises(ValueError):
                _req(symbol="X", builder=BUILDER_A, fee_rate=bad)
        with pytest.raises(TypeError):
            PlaceOrderRequest(
                **{
                    "symbol": "X",
                    "side": Side.BUY,
                    "type": "MARKET",
                    "builder": BUILDER_A,
                    "fee_rate": 0.0001,
                }
            )

    def test_absolute_cap(self):
        assert (
            _req(symbol="X", builder=BUILDER_A, fee_rate=Decimal("0.001")).to_params()["feeRate"]
            == "0.001"
        )
        with pytest.raises(ValueError):
            _req(symbol="X", builder=BUILDER_A, fee_rate=Decimal("0.0011"))

    def test_decimal_canonicalization(self):
        req = _req(symbol="X", builder=BUILDER_A, fee_rate=Decimal("1E-4"))
        assert req.to_params()["feeRate"] == "0.0001" and isinstance(req.fee_rate, Decimal)


class TestRouting:
    async def test_builder_a_gets_a(self):
        d = await _resolve()
        assert d.kind == VALID and d.attribution is not None
        assert d.attribution.builder == BUILDER_A and d.attribution.fee_rate == Decimal(CONFIG_FEE)

    async def test_builder_b_gets_b_no_cross_leak(self):
        d = await _resolve("b", row=builder_row(BUILDER_B), signer=SIGNER_B, builder=BUILDER_B)
        assert d.kind == VALID and d.attribution is not None and d.attribution.builder == BUILDER_B
        d2 = await _resolve("b", row=builder_row(BUILDER_B), signer=SIGNER_B, builder=BUILDER_A)
        assert d2.kind == UNAVAIL and d2.attribution is None

    async def test_direct_gets_nothing(self):
        d = await _resolve("d", row=direct_row(), val=False)
        assert d.kind == AttributionKind.DIRECT and d.attribution is None

    async def test_missing_snapshot_not_direct(self):
        assert (await _resolve(row=builder_row(builder=None))).kind == UNAVAIL

    async def test_corrupt_fee_not_direct(self):
        assert (await _resolve(row=builder_row(fee="not-a-decimal"))).kind == UNAVAIL

    async def test_config_mismatch_invalid(self):
        assert (await _resolve(row=builder_row(BUILDER_A), builder=BUILDER_B)).kind == UNAVAIL
        assert (await _resolve(row=builder_row(fee="0.0001"), fee="0.0002")).kind == UNAVAIL

    async def test_agent_expiry_and_signer_mismatch(self):
        cases = (
            await _resolve(row=builder_row(builder_agent_expires_at_ms=PAST_MS)),
            await _resolve(val=valid_validation(expired_ms=PAST_MS)),
            await _resolve(val=valid_validation(SIGNER_A), signer=SIGNER_B),
        )
        assert all(d.kind == UNAVAIL for d in cases)

    async def test_ui_ttl_does_not_remove_attribution(self):
        assert (
            await _resolve(row=builder_row(builder_verified_at="2020-01-01T00:00:00+00:00"))
        ).kind == VALID

    async def test_expiring_warning_window_keeps_attribution(self):
        soon = NOW_MS + 6 * 86_400_000
        d = await _resolve(
            row=builder_row(builder_agent_expires_at_ms=soon), val=valid_validation(expired_ms=soon)
        )
        assert d.kind == VALID


class TestStrictPermissions:
    @pytest.mark.parametrize("bad", [None, 0, False, 2, -1, 1.5, "garbage", "yes", "", "2", "0"])
    async def test_malformed_can_read_fails_closed(self, bad):
        d = await _resolve(val=valid_validation(can_read=bad))
        assert d.kind == UNAVAIL and d.attribution is None

    @pytest.mark.parametrize("bad", [None, 0, False, 2, "garbage", "no"])
    async def test_malformed_can_perp_fails_closed(self, bad):
        d = await _resolve(val=valid_validation(can_perp_trade=bad))
        assert d.kind == UNAVAIL and d.attribution is None

    @pytest.mark.parametrize(
        "bad", [None, 1, True, 2, -1, 1.5, "garbage", "true", "True", "1", "yes"]
    )
    async def test_malformed_can_withdraw_fails_closed(self, bad):
        d = await _resolve(val=valid_validation(can_withdraw=bad))
        assert d.kind == UNAVAIL and d.attribution is None

    @pytest.mark.parametrize("good", [False, 0, "0", "false", "False", " FALSE "])
    async def test_strict_false_withdraw_stays_valid(self, good):
        assert (await _resolve(val=valid_validation(can_withdraw=good))).kind == VALID

    @pytest.mark.parametrize("good", [True, 1, "1", "true", "True", " TRUE "])
    async def test_strict_true_read_perp_stays_valid(self, good):
        assert (
            await _resolve(val=valid_validation(can_read=good, can_perp_trade=good))
        ).kind == VALID


class TestTimeInForce:
    def test_absent_by_default_byte_compatible(self):
        assert "timeInForce" not in _req("LIMIT").to_params()

    def test_gtc_present_and_normalized(self):
        req = _req("LIMIT", time_in_force="gtc")
        assert req.time_in_force == "GTC" and req.to_params()["timeInForce"] == "GTC"

    def test_garbage_rejected(self):
        with pytest.raises(ValueError):
            _req("LIMIT", time_in_force="ALWAYS")
