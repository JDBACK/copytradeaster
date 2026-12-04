"""Shared domain, Aster DTO, execution-action, and client factories for tests."""

from __future__ import annotations

from decimal import Decimal
from typing import Any

import httpx
from eth_account import Account

from copytradeaster.aster import models as _am
from copytradeaster.aster.rate_limits import RateLimits
from copytradeaster.aster.trading_api import AsterClient
from copytradeaster.domain import models as _dm
from copytradeaster.storage.repositories import AgentValidation

TEST_KEY, TEST_MAIN_KEY = "0x" + "33" * 32, "0x" + "44" * 32
TEST_USER_ADDR, TEST_SIGNER_B = "0x" + "aa" * 20, "0x" + "bb" * 20
TEST_SIGNER_ADDR = Account.from_key(TEST_KEY).address
TEST_BUILDER_ADDR, TEST_CONFIG_FEE = "0x" + "11" * 20, "0.0001"
TEST_NOW_MS, TEST_FUTURE_MS = 1_700_000_000_000, 4_102_444_800_000
TEST_BASE_URL = "https://fapi.test"

_AGENT_A = {"agentAddress": TEST_SIGNER_ADDR, "agentName": "copytradeaster"}
_AGENT_B = {"expired": TEST_NOW_MS + 29 * 86_400_000, "ipWhitelist": "203.0.113.7/32"}
_AGENT_C = {"canRead": True, "canSpotTrade": False, "canPerpTrade": True, "canWithdraw": False}
_AGENT_BASE: dict[str, Any] = {**_AGENT_A, **_AGENT_B, **_AGENT_C}
_BUILDER_A = {"userAddress": TEST_USER_ADDR, "builderAddress": TEST_BUILDER_ADDR}
_BUILDER_BASE: dict[str, Any] = {
    **_BUILDER_A,
    "builderName": "copytradeaster",
    "maxFeeRate": TEST_CONFIG_FEE,
}
_BAL_A = {"asset": "USDT", "balance": "1000", "availableBalance": "1000", "crossUnPnl": "0"}
_BAL_BASE: dict[str, Any] = {**_BAL_A, "crossWalletBalance": "1000", "maxWithdrawAmount": "1000"}


class _StubAsterDeps:
    def __init__(self) -> None:
        self.n = 10_000

    def identity(self, account_id: str) -> _dm.TradingIdentity:
        return _dm.TradingIdentity(account_id, TEST_USER_ADDR, TEST_SIGNER_ADDR, 714)

    def private_key(self, account_id: str) -> str:
        return TEST_KEY

    def main_private_key(self, account_id: str) -> str | None:
        return None

    async def next_nonce(self, signer: str) -> int:
        self.n += 1
        return self.n


def make_fill(
    trade_id: int,
    side: str = "BUY",
    qty: str | Decimal = "1",
    price: str | Decimal = "100",
    realized_pnl: str | Decimal = "0",
    **ov: Any,
) -> _am.UserTradeDTO:
    g, q, p = ov.get, Decimal(str(qty)), Decimal(str(price))
    t = g("time", g("t"))
    a = {
        "id": trade_id,
        "orderId": g("order_id", trade_id),
        "symbol": g("symbol", g("sym", "BTCUSDT")),
    }
    b = {
        "side": side,
        "positionSide": g("position_side", g("leg", "BOTH")),
        "qty": str(q),
        "price": str(p),
    }
    c = {"quoteQty": str(g("quote_qty", q * p)), "realizedPnl": str(realized_pnl)}
    d = {
        "commission": str(g("commission", "0.1")),
        "commissionAsset": g("commission_asset", "USDT"),
    }
    return _am.UserTradeDTO.model_validate(
        {**a, **b, **c, **d, "time": trade_id if t is None else t}
    )


def make_income_flow(
    tran_id: int | str, trade_id: str = "", amount: str | Decimal = "-0.1", time: int = 1, **ov: Any
) -> _am.IncomeDTO:
    g = ov.get
    a = {
        "symbol": g("symbol", g("sym", "BTCUSDT")),
        "incomeType": g("income_type", g("kind", "COMMISSION")),
    }
    b = {"income": str(amount), "asset": g("asset", "USDT"), "time": g("t", time)}
    return _am.IncomeDTO.model_validate({**a, **b, "tranId": str(tran_id), "tradeId": trade_id})


def make_position(symbol: str = "BTCUSDT", qty: str | Decimal = "0", **ov: Any) -> _am.PositionDTO:
    g = ov.get
    a = {"symbol": symbol, "positionAmt": str(qty), "entryPrice": str(g("entry_price", "0"))}
    b = {"markPrice": str(g("mark_price", "65000")), "leverage": g("leverage", 3)}
    c = {
        "liquidationPrice": str(g("liquidation_price", "0")),
        "marginType": g("margin_type", "CROSSED"),
    }
    d = {
        "positionSide": g("position_side", "BOTH"),
        "unRealizedProfit": str(g("unrealized_profit", "0")),
    }
    return _am.PositionDTO.model_validate({**a, **b, **c, **d})


def make_position_state(
    symbol: str = "BTCUSDT",
    qty: str | Decimal = "0.05",
    *,
    pos_side: _dm.PosSide = _dm.PosSide.BOTH,
    **ov: Any,
) -> _dm.PositionState:
    g = ov.get
    ep, mp = Decimal(str(g("entry_price", "65000"))), Decimal(str(g("mark_price", "65000")))
    lp, tp = Decimal(str(g("liquidation_price", "30000"))), g("take_profit", g("tp"))
    head = (_dm.PositionKey(symbol, pos_side), Decimal(str(qty)), ep, g("leverage", 20), mp, lp)
    return _dm.PositionState(*head, g("stop"), tp, margin_type=g("margin_type", "CROSSED"))


def make_action(kind: _dm.ActionKind, symbol: str = "BTCUSDT", **ov: Any) -> _dm.ExecutionAction:
    if (payload := ov.get("payload")) is not None:
        body = dict(payload)
    else:
        body = {
            "symbol": symbol,
            "side": ov.get("side", "BUY"),
            "type": ov.get("order_type", "MARKET"),
        }
        if (qty := ov.get("qty", "0.05")) is not None:
            body["quantity"] = str(qty)
        if (sp := ov.get("stop_price")) is not None:
            body["stopPrice"] = str(sp)
    coid, rep = ov.get("client_order_id"), ov.get("replaces_client_order_id")
    return _dm.ExecutionAction(
        kind, symbol, body, coid, rep, ov.get("priority", 1), ov.get("depends_on_action_id")
    )


def make_open_action(symbol: str = "BTCUSDT", **ov: Any) -> _dm.ExecutionAction:
    return make_action(_dm.ActionKind.MARKET_OPEN, symbol, **{"side": "BUY", **ov})


def make_close_action(symbol: str = "BTCUSDT", **ov: Any) -> _dm.ExecutionAction:
    return make_action(_dm.ActionKind.MARKET_CLOSE, symbol, **{"side": "SELL", **ov})


def _prot(
    kind: _dm.ActionKind, otype: str, cid: str, sym: str, sp: str, ov: dict[str, Any]
) -> _dm.ExecutionAction:
    a = {"side": "SELL", "qty": None, "order_type": otype, "stop_price": sp}
    return make_action(kind, sym, **{**a, "client_order_id": cid, "priority": 2, **ov})


def make_stop_action(
    symbol: str = "BTCUSDT", stop_price: str = "64500", **ov: Any
) -> _dm.ExecutionAction:
    return _prot(_dm.ActionKind.PLACE_STOP, "STOP_MARKET", "ct-stop-1", symbol, stop_price, ov)


def make_tp_action(
    symbol: str = "BTCUSDT", stop_price: str = "66500", **ov: Any
) -> _dm.ExecutionAction:
    return _prot(_dm.ActionKind.PLACE_TP, "TAKE_PROFIT_MARKET", "ct-tp-1", symbol, stop_price, ov)


def make_account_row(
    *,
    source: str = "builder",
    builder: str | None = TEST_BUILDER_ADDR,
    fee: str | None = TEST_CONFIG_FEE,
    **ov: Any,
) -> dict[str, Any]:
    b = {"builder_address": builder, "builder_name": "copytradeaster", "builder_max_fee_rate": fee}
    t = {
        "builder_agent_expires_at_ms": TEST_FUTURE_MS,
        "builder_verified_at": "2026-01-01T00:00:00+00:00",
    }
    meta = {**b, **t} if source == "builder" else dict.fromkeys((*b, *t), None)
    return {"role": "follower", "enabled": 1, "identity_source": source, **meta, **ov}


def make_agent_validation(
    *, signer: str = TEST_SIGNER_ADDR, as_dict: bool = False, **ov: Any
) -> AgentValidation | dict[str, Any]:
    b1, b0 = (1, 0) if as_dict else (True, False)
    a = {"signer_address": signer, "can_read": b1, "can_perp_trade": b1, "can_withdraw": b0}
    base: dict[str, Any] = {**a, "expired_ms": TEST_FUTURE_MS, "ip_whitelist": "0.0.0.0/0"}
    if not as_dict:
        base.update({"status": "VALID", "checked_at": "2026-08-23T12:00:00+00:00"})
    base.update(ov)
    return base if as_dict else AgentValidation.from_mapping(base)


def make_agent_dto(**ov: Any) -> _am.AgentDTO:
    return _am.AgentDTO.model_validate({**_AGENT_BASE, **ov})


def make_builder_dto(**ov: Any) -> _am.BuilderDTO:
    return _am.BuilderDTO.model_validate({**_BUILDER_BASE, **ov})


def make_balance_dto(**ov: Any) -> _am.BalanceDTO:
    return _am.BalanceDTO.model_validate({**_BAL_BASE, **ov})


def make_aster_client(**ov: Any) -> AsterClient:
    s, g = _StubAsterDeps(), ov.get
    lim = g("limiter") or RateLimits(10**9, 10**9, 10**9)
    head = (g("http") or httpx.AsyncClient(), g("base_url", TEST_BASE_URL), lim)
    return AsterClient(
        *head, g("identities") or s, g("keys") or s, g("nonces") or s, dry_run=g("dry_run", False)
    )
