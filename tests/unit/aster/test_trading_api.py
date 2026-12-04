from decimal import Decimal as D

import httpx
import pytest
import respx
from eth_account import Account

from copytradeaster.aster.rate_limits import RateLimits
from copytradeaster.aster.trading_api import AsterError, PlaceOrderRequest, RateLimitError
from copytradeaster.domain.models import PosSide, Side
from tests.unit.aster.conftest import (
    BASE,
    KEY,
    ORDER_RESPONSE,
    SIGNER,
    USER,
    make_client,
    recover_eip712,
    sent_pairs,
)

__all__ = ["ORDER_RESPONSE", "make_client"]


def _req(symbol="BTCUSDT", side=Side.BUY, otype="MARKET", qty=D("1"), coid="ct-1", **kw):
    return PlaceOrderRequest(
        symbol=symbol, side=side, type=otype, quantity=qty, new_client_order_id=coid, **kw
    )


class TestToParams:
    def test_omits_none_and_formats_decimal(self):
        params = _req(
            side=Side.SELL,
            otype="STOP_MARKET",
            qty=D("0.05"),
            coid="ct-abc",
            stop_price=D(64500),
            reduce_only=True,
            position_side=PosSide.BOTH,
            working_type="MARK_PRICE",
        ).to_params()
        assert params == {
            "symbol": "BTCUSDT",
            "side": "SELL",
            "type": "STOP_MARKET",
            "quantity": "0.05",
            "stopPrice": "64500",
            "reduceOnly": "true",
            "newClientOrderId": "ct-abc",
            "newOrderRespType": "ACK",
            "workingType": "MARK_PRICE",
        }
        assert not {"price", "positionSide", "closePosition"} & params.keys()

    def test_hedge_position_side_included(self):
        r = _req("ETHUSDT", Side.SELL, coid="ct-h", position_side=PosSide.SHORT)
        assert r.to_params()["positionSide"] == "SHORT"

    def test_decimal_no_exponent(self):
        assert _req("X", qty=D("1E-3"), coid="c").to_params()["quantity"] == "0.001"

    def test_working_type_only_for_conditional(self):
        assert "workingType" not in _req("X", coid="c", working_type="MARK_PRICE").to_params()
        sl = PlaceOrderRequest(
            symbol="X",
            side=Side.SELL,
            type="STOP",
            quantity=D(1),
            price=D(99),
            stop_price=D(100),
            working_type="MARK_PRICE",
        )
        assert sl.to_params()["workingType"] == "MARK_PRICE"


class TestSignedRequests:
    @respx.mock
    async def test_signature_present_and_covers_params(self, limiter):
        route = respx.post(f"{BASE}/fapi/v3/order").respond(json=ORDER_RESPONSE)
        r = _req(qty=D("0.002"), coid="ct-x", new_order_resp_type="RESULT")
        assert (await make_client(limiter).place_order("copyc1", r)).status == "FILLED"
        pairs = sent_pairs(route.calls[0])
        sent = dict(pairs)
        sig = sent.pop("signature")
        assert [k for k, _ in pairs if k != "signature"][-3:] == ["user", "signer", "nonce"]
        assert sent["user"] == USER and sent["signer"] == SIGNER
        qs = "&".join(f"{k}={v}" for k, v in pairs if k != "signature")
        types = {"Message": [{"name": "msg", "type": "string"}]}
        assert (
            recover_eip712(types, {"msg": qs}, sig, chain_id=714) == Account.from_key(KEY).address
        )

    @respx.mock
    async def test_param_order_stable(self, limiter):
        route = respx.get(f"{BASE}/fapi/v3/openOrders").respond(json=[])
        client = make_client(limiter)
        await client.open_orders("copyc1", symbol="BTCUSDT")
        await client.open_orders("copyc1", symbol="BTCUSDT")
        p1, p2 = sent_pairs(route.calls[0]), sent_pairs(route.calls[1])
        assert [k for k, _ in p1] == [k for k, _ in p2]
        assert dict(p1)["symbol"] == dict(p2)["symbol"] == "BTCUSDT"

    @respx.mock
    async def test_symbol_open_orders_falls_back_to_active_all_orders(self, limiter):
        respx.get(f"{BASE}/fapi/v3/openOrders").respond(
            status_code=400, json={"code": -1000, "msg": "System error"}
        )
        rows = [
            {**ORDER_RESPONSE, "orderId": oid, "status": st}
            for oid, st in ((11, "NEW"), (12, "PARTIALLY_FILLED"), (13, "FILLED"), (14, "CANCELED"))
        ]
        all_orders = respx.get(f"{BASE}/fapi/v3/allOrders").respond(json=rows)
        orders = await make_client(limiter).open_orders("copyc1", symbol="BTCUSDT")
        assert [o.order_id for o in orders] == [11, 12]
        sent = dict(all_orders.calls[0].request.url.params)
        assert sent["symbol"] == "BTCUSDT" and sent["limit"] == "1000"

    @respx.mock
    async def test_all_symbol_open_orders_never_degrades_to_partial_history(self, limiter):
        respx.get(f"{BASE}/fapi/v3/openOrders").respond(
            status_code=400, json={"code": -1000, "msg": "System error"}
        )
        history = respx.get(f"{BASE}/fapi/v3/allOrders").respond(json=[])
        with pytest.raises(AsterError) as exc:
            await make_client(limiter).open_orders("copyc1")
        assert exc.value.code == -1000 and not history.called

    @respx.mock
    async def test_query_order_minus2013_returns_none(self):
        respx.get(f"{BASE}/fapi/v3/order").respond(json={"code": -2013, "msg": "no such order"})
        assert (
            await make_client().query_order("copyc1", "BTCUSDT", orig_client_order_id="gone")
            is None
        )

    @respx.mock
    async def test_query_order_history_finds_filled_order_by_client_id(self):
        body = [
            {**ORDER_RESPONSE, "orderId": 10, "clientOrderId": "other"},
            {**ORDER_RESPONSE, "orderId": 11, "clientOrderId": "ct-target"},
        ]
        history = respx.get(f"{BASE}/fapi/v3/allOrders").respond(json=body)
        order = await make_client().query_order_history(
            "copyc1", "BTCUSDT", orig_client_order_id="ct-target"
        )
        assert order is not None and order.order_id == 11
        sent = dict(history.calls[0].request.url.params)
        assert sent["symbol"] == "BTCUSDT" and sent["limit"] == "1000"

    @respx.mock
    async def test_query_order_history_absent_on_complete_page_returns_none(self):
        respx.get(f"{BASE}/fapi/v3/allOrders").respond(json=[])
        res = await make_client().query_order_history(
            "copyc1", "BTCUSDT", orig_client_order_id="ct-missing"
        )
        assert res is None

    @respx.mock
    async def test_query_order_history_full_page_cannot_prove_absence(self):
        rows = [
            {**ORDER_RESPONSE, "orderId": i, "clientOrderId": f"other-{i}"} for i in range(1000)
        ]
        respx.get(f"{BASE}/fapi/v3/allOrders").respond(json=rows)
        with pytest.raises(AsterError, match="window saturated"):
            await make_client().query_order_history(
                "copyc1", "BTCUSDT", orig_client_order_id="ct-missing"
            )

    @respx.mock
    async def test_429_raises_rate_limit_error(self):
        respx.get(f"{BASE}/fapi/v3/balance").respond(
            status_code=429, json={"code": -1003, "msg": "too many"}
        )
        with pytest.raises(RateLimitError):
            await make_client().balance("copyc1")

    @respx.mock
    async def test_negative_code_raises_aster_error(self):
        respx.post(f"{BASE}/fapi/v3/order").respond(json={"code": -2019, "msg": "margin"})
        with pytest.raises(AsterError) as exc:
            await make_client().place_order("copyc1", _req())
        assert exc.value.code == -2019


class TestDryRun:
    async def test_dry_run_makes_no_http_and_returns_stub(self):
        with respx.mock(assert_all_called=False):
            route = respx.post(f"{BASE}/fapi/v3/order").respond(json=ORDER_RESPONSE)
            order = await make_client(dry_run=True).place_order(
                "copyc1", _req(coid="ct-d", new_order_resp_type="RESULT")
            )
            assert order.status == "DRY_RUN" and order.client_order_id == "ct-d"
            assert len(route.calls) == 0


class TestWeights:
    @respx.mock
    async def test_weights_reach_limiter(self):
        seen: list[tuple[str, int]] = []

        class SpyLimiter(RateLimits):
            async def acquire_request(self, weight: int) -> None:
                seen.append(("req", weight))

        bal = {"asset": "USDT", "balance": "1", "crossWalletBalance": "1", "crossUnPnl": "0"}
        route = respx.get(f"{BASE}/fapi/v3/balance").respond(
            json=[{**bal, "availableBalance": "1", "maxWithdrawAmount": "1"}]
        )
        await make_client(SpyLimiter(10**9, 10**9, 10**9), dry_run=True).balance("copyc1")
        assert ("req", 5) in seen and len(route.calls) == 1


class TestEx2ReadOnlyGetRetries:
    @respx.mock
    async def test_signed_and_public_get_retry_transient_errors_with_fresh_nonces(
        self, monkeypatch
    ):
        sleeps: list[float] = []

        async def fake_sleep(delay: float) -> None:
            sleeps.append(delay)

        monkeypatch.setattr("copytradeaster.aster.trading_api.asyncio.sleep", fake_sleep)

        pr_route = respx.get(f"{BASE}/fapi/v3/positionRisk").mock(
            side_effect=[
                httpx.Response(400, json={"code": -1000, "msg": "Signature check failed"}),
                httpx.Response(503, text="<html>503 Service Unavailable</html>"),
                httpx.Response(200, json=[]),
            ]
        )
        bal_route = respx.get(f"{BASE}/fapi/v3/balance").mock(
            side_effect=[
                httpx.ReadTimeout("timed out"),
                httpx.Response(
                    200,
                    json=[
                        {
                            "asset": "USDT",
                            "balance": "100",
                            "crossWalletBalance": "100",
                            "crossUnPnl": "0",
                            "availableBalance": "100",
                            "maxWithdrawAmount": "100",
                        }
                    ],
                ),
            ]
        )
        oo_route = respx.get(f"{BASE}/fapi/v3/openOrders").mock(
            side_effect=[
                httpx.Response(400, json={"code": -1000, "msg": "System error"}),
                httpx.Response(200, json=[]),
            ]
        )
        time_route = respx.get(f"{BASE}/fapi/v3/time").mock(
            side_effect=[
                httpx.Response(504, text="Gateway Timeout"),
                httpx.Response(200, json={"serverTime": 1700000000000}),
            ]
        )

        client = make_client()
        assert await client.position_risk("copyc1") == []
        assert len(pr_route.calls) == 3
        nonces = [int(dict(sent_pairs(call))["nonce"]) for call in pr_route.calls]
        assert len(set(nonces)) == 3 and nonces == sorted(nonces)

        balances = await client.balance("copyc1")
        assert len(balances) == 1 and len(bal_route.calls) == 2

        assert await client.open_orders("copyc1") == []
        assert len(oo_route.calls) == 2

        assert await client.server_time() == 1700000000000
        assert len(time_route.calls) == 2

        assert sleeps == [0.2, 0.4, 0.2, 0.2, 0.2]

    @respx.mock
    async def test_mutations_rate_limits_and_business_errors_are_never_retried(self, monkeypatch):
        sleeps: list[float] = []

        async def fake_sleep(delay: float) -> None:
            sleeps.append(delay)

        monkeypatch.setattr("copytradeaster.aster.trading_api.asyncio.sleep", fake_sleep)

        post_order = respx.post(f"{BASE}/fapi/v3/order").respond(
            status_code=503, json={"code": -1000, "msg": "Signature check failed"}
        )
        del_order = respx.delete(f"{BASE}/fapi/v3/order").respond(
            status_code=400, json={"code": -1000, "msg": "Unknown"}
        )
        post_margin = respx.post(f"{BASE}/fapi/v3/positionMargin").respond(
            status_code=504, json={"code": -1007, "msg": "Timeout"}
        )
        get_bal_429 = respx.get(f"{BASE}/fapi/v3/balance").respond(
            status_code=429, json={"code": -1003, "msg": "Rate limit"}
        )
        get_order_2013 = respx.get(f"{BASE}/fapi/v3/order").respond(
            status_code=400, json={"code": -2013, "msg": "Order does not exist"}
        )
        get_pr_perm = respx.get(f"{BASE}/fapi/v3/positionRisk").respond(
            status_code=400, json={"code": -1000, "msg": "Persistent error"}
        )

        client = make_client()
        req = PlaceOrderRequest(
            symbol="BTCUSDT",
            side=Side.BUY,
            type="MARKET",
            quantity=D("0.01"),
            new_client_order_id="ct-no-retry",
        )
        with pytest.raises(AsterError):
            await client.place_order("copyc1", req)
        with pytest.raises(AsterError):
            await client.cancel_order("copyc1", "BTCUSDT", orig_client_order_id="ct-no-retry")
        with pytest.raises(AsterError):
            await client.modify_position_margin("copyc1", "BTCUSDT", D("10"), add=False)
        with pytest.raises(RateLimitError):
            await client.balance("copyc1")
        assert await client.query_order("copyc1", "BTCUSDT", orig_client_order_id="gone") is None

        assert len(post_order.calls) == 1
        assert len(del_order.calls) == 1
        assert len(post_margin.calls) == 1
        assert len(get_bal_429.calls) == 1
        assert len(get_order_2013.calls) == 1
        assert sleeps == []

        with pytest.raises(AsterError) as exc_info:
            await client.position_risk("copyc1")
        assert exc_info.value.code == -1000
        assert len(get_pr_perm.calls) == 3
        assert sleeps == [0.2, 0.4]
