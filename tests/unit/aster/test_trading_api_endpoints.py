"""Endpoint coverage for AsterClient: leverage, margin, position mode, listenKey, exchangeInfo."""

from decimal import Decimal

import pytest
import respx

from copytradeaster.aster.trading_api import AsterError
from copytradeaster.trading.leverage import LeverageError, _max_initial_leverage
from tests.unit.aster.conftest import BASE, ORDER_RESPONSE, make_client


@respx.mock
async def test_set_leverage_sends_params():
    route = respx.post(f"{BASE}/fapi/v3/leverage").respond(json={"leverage": 20})
    await make_client().set_leverage("copyc1", "BTCUSDT", 20)
    sent = dict(route.calls[0].request.url.params)
    assert sent["symbol"] == "BTCUSDT" and sent["leverage"] == "20"


@respx.mock
@pytest.mark.parametrize(
    ("symbol", "body", "expected"),
    [
        (
            "BTCUSDT",
            [
                {
                    "symbol": "BTCUSDT",
                    "brackets": [
                        {"bracket": 1, "initialLeverage": 50},
                        {"bracket": 2, "initialLeverage": 200},
                    ],
                }
            ],
            [50, 200],
        ),
        (
            "ETHUSDT",
            {"symbol": "ETHUSDT", "brackets": [{"bracket": 1, "initialLeverage": 75}]},
            [75],
        ),
    ],
    ids=["live-list-shape", "documented-object-shape"],
)
async def test_leverage_bracket_shapes(symbol, body, expected):
    route = respx.get(f"{BASE}/fapi/v3/leverageBracket").respond(json=body)
    resp = await make_client().leverage_bracket("copyc1", symbol)
    assert resp.symbol == symbol and [b.initial_leverage for b in resp.brackets] == expected
    assert dict(route.calls[0].request.url.params)["symbol"] == symbol


@respx.mock
async def test_leverage_bracket_empty_brackets_fail_closed_in_manager():
    respx.get(f"{BASE}/fapi/v3/leverageBracket").respond(json={"symbol": "SOLUSDT", "brackets": []})
    resp = await make_client().leverage_bracket("copyc1", "SOLUSDT")
    assert resp.brackets == []
    with pytest.raises(LeverageError):
        _max_initial_leverage(resp)


@respx.mock
@pytest.mark.parametrize("value", ["200", True])
async def test_leverage_bracket_rejects_coerced_initial_leverage(value):
    body = {"symbol": "SOLUSDT", "brackets": [{"bracket": 1, "initialLeverage": value}]}
    respx.get(f"{BASE}/fapi/v3/leverageBracket").respond(json=body)
    with pytest.raises(AsterError):
        await make_client().leverage_bracket("copyc1", "SOLUSDT")


@respx.mock
async def test_set_margin_type_swallows_no_change_and_normalizes():
    respx.post(f"{BASE}/fapi/v3/marginType").respond(json={"code": -4046, "msg": "No need"})
    await make_client().set_margin_type("copyc1", "BTCUSDT", "CROSSED")
    route = respx.post(f"{BASE}/fapi/v3/marginType").respond(json={"code": 200})
    await make_client().set_margin_type("copyc1", "BTCUSDT", " cross ")
    assert dict(route.calls[0].request.url.params)["marginType"] == "CROSSED"


async def test_set_margin_type_rejects_unknown_spelling_before_http():
    with pytest.raises(ValueError, match="CROSSED or ISOLATED"):
        await make_client().set_margin_type("copyc1", "BTCUSDT", "PORTFOLIO")


@respx.mock
@pytest.mark.parametrize(
    ("code", "msg", "margin_type"),
    [(-1000, "boom", "CROSSED"), (-4045, "MAX_STOP_ORDER_EXCEEDED", "ISOLATED")],
    ids=["other-error", "does-not-swallow-4045"],
)
async def test_set_margin_type_reraises_non_4046_errors(code, msg, margin_type):
    respx.post(f"{BASE}/fapi/v3/marginType").respond(json={"code": code, "msg": msg})
    with pytest.raises(AsterError) as exc:
        await make_client().set_margin_type("copyc1", "BTCUSDT", margin_type)
    assert exc.value.code == code


@respx.mock
async def test_multi_assets_mode_get_set_and_rejects_non_bool():
    respx.get(f"{BASE}/fapi/v3/multiAssetsMargin").respond(json={"multiAssetsMargin": True})
    post = respx.post(f"{BASE}/fapi/v3/multiAssetsMargin").respond(json={"code": 200})
    client = make_client()
    assert await client.get_multi_assets_mode("copyc1") is True
    await client.set_multi_assets_mode("copyc1", False)
    assert dict(post.calls[0].request.url.params)["multiAssetsMargin"] == "false"
    respx.get(f"{BASE}/fapi/v3/multiAssetsMargin").respond(json={"multiAssetsMargin": "true"})
    with pytest.raises(ValueError, match="invalid multi-assets mode"):
        await client.get_multi_assets_mode("copyc1")


@respx.mock
async def test_position_mode_get_set():
    respx.get(f"{BASE}/fapi/v3/positionSide/dual").respond(json={"dualSidePosition": False})
    post = respx.post(f"{BASE}/fapi/v3/positionSide/dual").respond(json={"msg": "success"})
    client = make_client()
    assert await client.get_position_mode("main") is False
    await client.set_position_mode("main", dual=True)
    assert dict(post.calls[0].request.url.params)["dualSidePosition"] == "true"


@respx.mock
@pytest.mark.parametrize(
    ("raw", "expected"),
    [(True, True), (False, False), ("true", True), ("false", False), (" FALSE ", False)],
    ids=["bool-true", "bool-false", "str-true", "str-false", "str-false-padded"],
)
async def test_position_mode_parses_bool_and_string_flags(raw, expected):
    respx.get(f"{BASE}/fapi/v3/positionSide/dual").respond(json={"dualSidePosition": raw})
    assert await make_client().get_position_mode("main") is expected


@respx.mock
@pytest.mark.parametrize(
    "body",
    [
        {"dualSidePosition": "maybe"},
        {"dualSidePosition": ""},
        {"dualSidePosition": 1},
        {"dualSidePosition": None},
        {},
    ],
    ids=["word", "empty", "int", "null", "missing"],
)
async def test_position_mode_rejects_malformed_response(body):
    respx.get(f"{BASE}/fapi/v3/positionSide/dual").respond(json=body)
    with pytest.raises(ValueError, match="invalid position mode"):
        await make_client().get_position_mode("main")


@respx.mock
async def test_listen_key_lifecycle():
    s = respx.post(f"{BASE}/fapi/v3/listenKey").respond(json={"listenKey": "lk-1"})
    k = respx.put(f"{BASE}/fapi/v3/listenKey").respond(json={})
    c = respx.delete(f"{BASE}/fapi/v3/listenKey").respond(json={})
    client = make_client()
    assert await client.start_listen_key("main") == "lk-1"
    await client.keepalive_listen_key("main")
    await client.close_listen_key("main")
    assert s.called and k.called and c.called


@respx.mock
async def test_exchange_info_cached():
    filters = [
        {"filterType": "PRICE_FILTER", "minPrice": "0.01", "maxPrice": "100000", "tickSize": "0.1"},
        {"filterType": "LOT_SIZE", "minQty": "0.001", "maxQty": "1000", "stepSize": "0.001"},
        {"filterType": "MARKET_LOT_SIZE", "minQty": "0.001", "maxQty": "120", "stepSize": "0.001"},
        {"filterType": "MIN_NOTIONAL", "notional": "5"},
        {"filterType": "MAX_NUM_ORDERS", "limit": 200},
        {"filterType": "MAX_NUM_ALGO_ORDERS", "limit": 10},
        {"filterType": "PERCENT_PRICE", "multiplierUp": "1.05", "multiplierDown": "0.95"},
    ]
    sym = {
        "symbol": "BTCUSDT",
        "status": "TRADING",
        "contractType": "PERPETUAL",
        "triggerProtect": True,
        "filters": filters,
    }
    rl = {"rateLimitType": "REQUEST_WEIGHT", "interval": "MINUTE", "intervalNum": 1, "limit": 2400}
    route = respx.get(f"{BASE}/fapi/v3/exchangeInfo").respond(
        json={"symbols": [sym], "rateLimits": [rl]}
    )
    client = make_client()
    info = await client.exchange_info()
    await client.exchange_info()
    assert len(route.calls) == 1
    f = info.tradable_filters()["BTCUSDT"]
    assert f.tick_size.as_tuple().digits[-1] == 1 and str(f.min_notional) == "5"


@respx.mock
async def test_query_order_by_order_id_and_weights():
    body = {**ORDER_RESPONSE, "orderId": 7, "origQty": "1", "executedQty": "1", "updateTime": 5}
    route = respx.get(f"{BASE}/fapi/v3/order").respond(json=body)
    respx.get(f"{BASE}/fapi/v3/positionRisk").respond(json=[])
    respx.get(f"{BASE}/fapi/v3/openOrders").respond(json=[])
    client = make_client()
    order = await client.query_order("copyc1", "BTCUSDT", order_id=7)
    assert order is not None and order.order_id == 7
    assert dict(route.calls[0].request.url.params)["orderId"] == "7"
    await client.position_risk("copyc1")
    await client.open_orders("copyc1")


@respx.mock
async def test_mark_prices_are_decimal_whitelisted_and_drop_junk():
    body = [
        {"symbol": "BTCUSDT", "markPrice": "77977.64630626"},
        {"symbol": "ETHUSDT", "markPrice": "0"},
        {"symbol": "SOLUSDT", "markPrice": "not-a-number"},
        {"symbol": "OTHERUSDT", "markPrice": "12.5"},
        "not-a-row",
    ]
    route = respx.get(f"{BASE}/fapi/v3/premiumIndex").respond(json=body)
    client = make_client()
    prices = await client.mark_prices(["btcusdt", "ETHUSDT", "SOLUSDT"])
    assert prices == {"BTCUSDT": Decimal("77977.64630626")}
    assert isinstance(next(iter(prices.values())), Decimal)
    assert route.called and await client.mark_prices([]) == {}
