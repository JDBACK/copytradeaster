"""Builder fee accounting proof on real Aster Testnet."""

from __future__ import annotations

import asyncio
import contextlib
import time
from decimal import Decimal as D

import httpx
import pytest

from copytradeaster.aster.rate_limits import RateLimits
from copytradeaster.aster.signing import next_nonce, prepare_signed_request
from copytradeaster.config import Settings
from copytradeaster.domain.models import PosSide, Side, TradingIdentity
from tests.testnet.support.builder_live import ensure_testnet_guard, load_api_wallet_section
from tests.testnet.support.live_acceptance import SYMBOL
from tests.testnet.support.live_matrix import wait_for

pytestmark = pytest.mark.testnet

QUANTITY = D("0.001")
LEDGER_WAIT_S = 12.0
ALLOWED_INCOME_TYPES = frozenset({"COMMISSION", "REALIZED_PNL", "FUNDING_FEE"})


class _Api:
    def __init__(
        self, http: httpx.AsyncClient, base_url: str, identity: TradingIdentity, key: str
    ) -> None:
        self._http, self._base = http, base_url.rstrip("/")
        self._identity, self._key = identity, key
        self._limiter = RateLimits(2400, 1200, 100)

    async def req(
        self, method: str, path: str, params: dict[str, str], *, weight: int = 5
    ) -> object:
        await self._limiter.acquire_request(weight)
        _, full = prepare_signed_request(params, self._identity, self._key, next_nonce())
        kw = {} if method == "GET" else {"content": b""}
        resp = await self._http.request(method, f"{self._base}{path}?{full}", **kw)
        body = resp.json()
        code = int(body.get("code", 0) or 0) if isinstance(body, dict) else 0
        if resp.status_code >= 400 or code < 0:
            pytest.fail(f"signed {path} rejected ({resp.status_code}, code={code})")
        return body

    async def pos_amt(self, symbol: str) -> D:
        body = await self.req("GET", "/fapi/v3/positionRisk", {"symbol": symbol})
        rows = body if isinstance(body, list) else [body]
        return sum((D(str(r.get("positionAmt", "0"))) for r in rows), D(0))

    async def open_orders(self, symbol: str) -> list[dict]:
        body = await self.req("GET", "/fapi/v3/openOrders", {"symbol": symbol}, weight=1)
        return list(body) if isinstance(body, list) else []

    async def flatten(self, symbol: str, pos_side: PosSide) -> None:
        for order in await self.open_orders(symbol):
            with contextlib.suppress(Exception):
                await self.req(
                    "DELETE",
                    "/fapi/v3/order",
                    {"symbol": symbol, "origClientOrderId": str(order["clientOrderId"])},
                    weight=1,
                )
        amount = await self.pos_amt(symbol)
        if amount == 0:
            return
        params = {
            "symbol": symbol,
            "side": (Side.SELL if amount > 0 else Side.BUY).value,
            "type": "MARKET",
            "quantity": format(abs(amount), "f"),
            "positionSide": pos_side.value,
            "newClientOrderId": f"feeacctflat-{int(time.time())}",
            **({"reduceOnly": "true"} if pos_side is PosSide.BOTH else {}),
        }
        await self.req("POST", "/fapi/v3/order", params, weight=1)

    async def round_trip(
        self,
        symbol: str,
        qty: D,
        pos_side: PosSide,
        *,
        builder: str | None,
        fee_rate: D | None,
        tag: str,
    ) -> list[str]:
        order_ids: list[str] = []
        for leg, side in (("open", Side.BUY), ("close", Side.SELL)):
            params = {
                "symbol": symbol,
                "side": side.value,
                "type": "MARKET",
                "quantity": format(qty, "f"),
                "positionSide": pos_side.value,
                "newOrderRespType": "RESULT",
                "newClientOrderId": f"feeacct-{tag}-{leg}-{int(time.time() * 1000)}",
                **({"reduceOnly": "true"} if pos_side is PosSide.BOTH and leg == "close" else {}),
                **(
                    {"builder": builder, "feeRate": format(fee_rate, "f")}
                    if builder is not None and fee_rate is not None
                    else {}
                ),
            }
            body = await self.req("POST", "/fapi/v3/order", params, weight=1)
            assert isinstance(body, dict)
            order_ids.append(str(body.get("orderId")))
            if leg == "open":

                async def _nonzero() -> bool:
                    return await self.pos_amt(symbol) != 0

                await wait_for(_nonzero, 10.0, "open order position", interval=0.5)
        return order_ids


async def test_builder_fee_is_inside_the_standard_commission() -> None:
    settings = Settings()
    base_url = str(settings.rest_base_url)
    ensure_testnet_guard(base_url)
    builder_address = str(settings.builder_address or "").strip()
    if not builder_address.startswith("0x"):
        pytest.skip("CT_BUILDER_ADDRESS is not configured")
    fee_rate = D(str(settings.max_fee_rate))
    if not fee_rate.is_finite() or fee_rate <= 0:
        pytest.skip("CT_MAX_FEE_RATE is not a positive rate")

    user, signer, key = load_api_wallet_section("copyc2")
    identity = TradingIdentity("copyc2", user, signer, chain_id=714)
    async with httpx.AsyncClient(timeout=httpx.Timeout(20)) as http:
        api = _Api(http, base_url, identity, key)
        info = await api.req("GET", "/fapi/v3/exchangeInfo", {}, weight=1)
        assert isinstance(info, dict)
        step = next(
            (
                D(str(f["stepSize"]))
                for s in info.get("symbols", [])
                if s.get("symbol") == SYMBOL
                for f in s.get("filters", [])
                if f.get("filterType") == "LOT_SIZE"
            ),
            None,
        )
        if step is None:
            pytest.skip(f"no exchangeInfo LOT_SIZE for {SYMBOL}")
        quantity = (QUANTITY // step) * step
        if quantity <= 0:
            pytest.skip(f"probe quantity is below the {SYMBOL} step {step}")
        if await api.pos_amt(SYMBOL) != 0 or await api.open_orders(SYMBOL):
            pytest.skip(f"{SYMBOL} is not flat with no open orders on copyc2")
        b_body = await api.req("GET", "/fapi/v3/builder", {})
        b_rows = b_body.get("rows", b_body) if isinstance(b_body, dict) else b_body
        if not (
            isinstance(b_rows, list)
            and any(
                str(r.get("builderAddress", "")).casefold() == builder_address.casefold()
                for r in b_rows
            )
        ):
            pytest.skip("copyc2 has not approved the configured Builder")

        dual = await api.req("GET", "/fapi/v3/positionSide/dual", {}, weight=30)
        assert isinstance(dual, dict)
        pos_side = PosSide.LONG if bool(dual.get("dualSidePosition")) else PosSide.BOTH
        start_ms = int(time.time() * 1000) - 60_000
        attributed_ids: list[str] = []
        control_ids: list[str] = []
        try:
            attributed_ids = await api.round_trip(
                SYMBOL, quantity, pos_side, builder=builder_address, fee_rate=fee_rate, tag="b"
            )
            await asyncio.sleep(4)
            control_ids = await api.round_trip(
                SYMBOL, quantity, pos_side, builder=None, fee_rate=None, tag="d"
            )
        finally:
            if await api.pos_amt(SYMBOL) != 0 or await api.open_orders(SYMBOL):
                await api.flatten(SYMBOL, pos_side)

        await asyncio.sleep(LEDGER_WAIT_S)
        end_ms = int(time.time() * 1000) + 1_000
        fills_body = await api.req(
            "GET",
            "/fapi/v3/userTrades",
            {"symbol": SYMBOL, "startTime": str(start_ms), "endTime": str(end_ms), "limit": "1000"},
        )
        flows_body = await api.req(
            "GET",
            "/fapi/v3/income",
            {"startTime": str(start_ms), "endTime": str(end_ms), "limit": "1000"},
            weight=30,
        )

    fills = list(fills_body) if isinstance(fills_body, list) else []
    flows = list(flows_body) if isinstance(flows_body, list) else []
    assert attributed_ids and control_ids, "both round trips must return order ids"

    attributed = [row for row in fills if str(row.get("orderId")) in set(attributed_ids)]
    control = [row for row in fills if str(row.get("orderId")) in set(control_ids)]
    assert len(attributed) >= 2, f"attributed fills not found in {attributed_ids}"
    assert len(control) >= 2, f"control fills not found in {control_ids}"

    def rate(row: dict) -> D:
        return (D(str(row["commission"])) / D(str(row["quoteQty"]))).quantize(D("0.000001"))

    control_rate, attributed_rate = rate(control[0]), rate(attributed[0])
    assert all(rate(row) == control_rate for row in control), (
        "control fills must share one taker rate"
    )
    assert all(rate(row) == attributed_rate for row in attributed), (
        "attributed fills must share one rate"
    )
    assert attributed_rate == control_rate + fee_rate, (
        "builder fee must be exactly CT_MAX_FEE_RATE on top of the control rate: "
        f"{attributed_rate} != {control_rate} + {fee_rate}"
    )

    commission_income: dict[str, D] = {}
    income_types: set[str] = set()
    for flow in flows:
        kind = str(flow.get("incomeType"))
        income_types.add(kind)
        if kind == "COMMISSION":
            trade_id = str(flow.get("tradeId", ""))
            commission_income[trade_id] = commission_income.get(trade_id, D(0)) + D(
                str(flow.get("income", "0"))
            )

    for row in attributed + control:
        trade_id = str(row.get("id"))
        assert trade_id in commission_income, f"no COMMISSION income for trade {trade_id}"
        assert D(str(row["commission"])) == -commission_income[trade_id], (
            "a fill's commission must equal the absolute value of its own "
            f"COMMISSION income row (trade {trade_id})"
        )
    assert income_types <= ALLOWED_INCOME_TYPES, (
        f"unexpected income types appeared: {sorted(income_types - ALLOWED_INCOME_TYPES)}"
    )
    assert "COMMISSION" in income_types
