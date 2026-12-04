from __future__ import annotations

import httpx
import respx

from copytradeaster.cli.main import _approve_builder, _emergency_close_all, _reconcile
from tests.support.factories import TEST_MAIN_KEY
from tests.unit.cli.conftest import TESTNET_BASE, seed_cli_accounts

EXCHANGE_INFO = {
    "symbols": [
        {
            "symbol": "BTCUSDT",
            "status": "TRADING",
            "contractType": "PERPETUAL",
            "filters": [
                {"filterType": "PRICE_FILTER", "tickSize": "0.1"},
                {
                    "filterType": "LOT_SIZE",
                    "minQty": "0.001",
                    "maxQty": "1000",
                    "stepSize": "0.001",
                },
                {"filterType": "MIN_NOTIONAL", "notional": "5"},
            ],
        }
    ],
    "rateLimits": [],
}
BALANCE_OK = [
    {
        "asset": "USDT",
        "balance": "1000",
        "crossWalletBalance": "1000",
        "crossUnPnl": "0",
        "availableBalance": "1000",
        "maxWithdrawAmount": "1000",
    }
]
ORDER_OK = {
    "orderId": 1,
    "clientOrderId": "ct-x",
    "symbol": "BTCUSDT",
    "side": "SELL",
    "type": "MARKET",
    "status": "FILLED",
    "origQty": "0.05",
    "executedQty": "0.05",
    "avgPrice": "65000",
    "price": "0",
    "stopPrice": "0",
    "reduceOnly": True,
    "closePosition": False,
    "positionSide": "BOTH",
    "workingType": "MARK_PRICE",
    "timeInForce": "GTC",
    "updateTime": 1,
}
POSITION_OPEN = {
    "symbol": "BTCUSDT",
    "positionAmt": "0.05",
    "entryPrice": "65000",
    "markPrice": "65000",
    "leverage": "20",
    "liquidationPrice": "100",
    "marginType": "cross",
    "positionSide": "BOTH",
    "unRealizedProfit": "0",
}


def _mock_reads(position_snapshots=None) -> None:
    respx.get(f"{TESTNET_BASE}/fapi/v3/time").respond(json={"serverTime": 1_000})
    respx.get(f"{TESTNET_BASE}/fapi/v3/exchangeInfo").respond(json=EXCHANGE_INFO)
    respx.get(f"{TESTNET_BASE}/fapi/v3/balance").respond(json=BALANCE_OK)
    respx.get(f"{TESTNET_BASE}/fapi/v3/openOrders").respond(json=[])
    if position_snapshots is None:
        respx.get(f"{TESTNET_BASE}/fapi/v3/positionRisk").respond(json=[])
    else:
        it = iter(position_snapshots)
        respx.get(f"{TESTNET_BASE}/fapi/v3/positionRisk").mock(
            side_effect=lambda _req: httpx.Response(200, json=next(it, []))
        )


@respx.mock
async def test_reconcile_creates_and_reports(cli_env, capsys):
    _, db_path = cli_env
    await seed_cli_accounts(db_path)
    _mock_reads()
    assert await _reconcile(None) == 0
    assert "copyc1: commands created: 0" in capsys.readouterr().out


@respx.mock
async def test_emergency_close_all_flattens(cli_env, capsys):
    _, db_path = cli_env
    await seed_cli_accounts(db_path)
    _mock_reads([[POSITION_OPEN], [], [], []])
    respx.post(f"{TESTNET_BASE}/fapi/v3/order").respond(json=ORDER_OK)
    assert await _emergency_close_all() == 0
    assert "flat verified twice" in capsys.readouterr().out


@respx.mock
async def test_approve_builder_reports_responses(cli_env, capsys):
    _, db_path = cli_env
    await seed_cli_accounts(db_path, follower_main_key=TEST_MAIN_KEY)
    respx.post(f"{TESTNET_BASE}/fapi/v3/approveAgent").respond(json={"code": 0, "msg": "ok"})
    respx.post(f"{TESTNET_BASE}/fapi/v3/approveBuilder").respond(json={"code": 0, "msg": "ok"})
    rc = await _approve_builder("all", "0.0001")
    captured = capsys.readouterr()
    assert rc == 0, captured.out + captured.err
    assert "approveAgent" in captured.out and "approveBuilder" in captured.out


@respx.mock
async def test_approve_builder_skips_without_main_key(cli_env, capsys):
    _, db_path = cli_env
    await seed_cli_accounts(db_path)
    assert await _approve_builder("all", None) == 1
    out = capsys.readouterr().out
    assert "WARN" in out and "skipped" in out
