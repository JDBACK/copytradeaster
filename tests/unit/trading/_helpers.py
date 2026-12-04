"""Shared local fixtures, doubles, and factories for trading unit tests."""

from __future__ import annotations

import dataclasses
from decimal import Decimal as D
from types import SimpleNamespace
from typing import Any

from copytradeaster.app import App
from copytradeaster.aster.models import LeverageBracketResponse
from copytradeaster.aster.trading_api import AsterError, PlaceOrderRequest
from copytradeaster.domain import models as dm
from copytradeaster.master.projector import MasterDelta, MasterState
from copytradeaster.storage import repositories as repos
from copytradeaster.storage.database import Database
from copytradeaster.trading.builder_attribution import BuilderAttributionProvider
from copytradeaster.trading.coordinator import Coordinator, FollowerRuntime
from copytradeaster.trading.executor import Executor
from copytradeaster.trading.leverage import LeverageManager
from copytradeaster.trading.reconciler import Reconciler
from copytradeaster.trading.registry import FollowerRegistry
from tests import support as sup
from tests.support import factories as fac

BUILDER_A, BUILDER_B = fac.TEST_BUILDER_ADDR, "0x2222222222222222222222222222222222222222"
CONFIG_FEE, NOW_MS, FUTURE_MS = fac.TEST_CONFIG_FEE, fac.TEST_NOW_MS, fac.TEST_FUTURE_MS
PAST_MS, SIGNER_A, SIGNER_B = 1_600_000_000_000, fac.TEST_SIGNER_ADDR, fac.TEST_SIGNER_B
BTC_FILTERS = dm.SymbolFilters("BTCUSDT", D("0.1"), D("0.001"), D("0.001"), D(1000), D(120), D(5))


def filters_provider() -> dict[str, dm.SymbolFilters]:
    return {"BTCUSDT": BTC_FILTERS}


def builder_row(builder: str = BUILDER_A, fee: str = CONFIG_FEE, **ov: Any) -> dict[str, Any]:
    return fac.make_account_row(source="builder", builder=builder, fee=fee, **ov)


def direct_row(**ov: Any) -> dict[str, Any]:
    return fac.make_account_row(source="direct", **ov)


def valid_validation(signer: str = SIGNER_A, **ov: Any) -> dict[str, Any]:
    res = fac.make_agent_validation(signer=signer, as_dict=True, **ov)
    assert isinstance(res, dict)
    return res


def builder_provider(
    rows: Any,
    vals: dict[str, Any],
    creds: dict[str, str],
    builder: str = BUILDER_A,
    fee: str = CONFIG_FEE,
) -> BuilderAttributionProvider:
    accts = rows if isinstance(rows, sup.FakeAccounts) else sup.FakeAccounts(rows)
    return BuilderAttributionProvider(
        accounts=accts,
        validations=sup.FakeValidations(vals),
        credentials=sup.FakeCreds(creds),
        builder_address=builder,
        builder_name="copytradeaster",
        max_fee_rate=fee,
        clock_ms=lambda: NOW_MS,
    )


async def seed_builder_db(
    db: Database, aid: str = "a", *, verified_at: str = "2026-01-01T00:00:00+00:00"
):
    accounts, validations = repos.AccountRepo(db), repos.AgentValidationRepo(db)
    await accounts.upsert(aid, "follower", "lbl", "0xuser000000000000000000000000000000000001")
    await accounts.set_builder_snapshot(
        aid,
        builder_address=BUILDER_A,
        builder_name="copytradeaster",
        builder_max_fee_rate=CONFIG_FEE,
        builder_agent_expires_at_ms=FUTURE_MS,
        builder_verified_at=verified_at,
    )
    await validations.upsert(
        aid, validation=fac.make_agent_validation(signer=SIGNER_A, checked_at=verified_at)
    )
    return accounts, validations


def open_action(
    qty: str = "0.05", coid: str | None = "ct-aaa", *, resp: bool = True, priority: int = 1
):
    payload = {"symbol": "BTCUSDT", "side": "BUY", "type": "MARKET", "quantity": qty}
    if resp:
        payload["newOrderRespType"] = "RESULT"
    return fac.make_open_action(payload=payload, client_order_id=coid, priority=priority)


def close_action(
    qty: str = "0.05",
    coid: str | None = "ct-close",
    *,
    position_side: str | None = "LONG",
    priority: int = 2,
):
    payload = {"symbol": "BTCUSDT", "side": "SELL", "type": "MARKET", "quantity": qty}
    if position_side is not None:
        payload.update({"positionSide": position_side, "newOrderRespType": "RESULT"})
    return fac.make_close_action(payload=payload, client_order_id=coid, priority=priority)


def stop_action(
    coid: str | None = "ct-bbb", stop: str = "64000", *, close_pos: bool = False, priority: int = 2
):
    extra = (
        {"closePosition": "true"}
        if close_pos
        else {"quantity": "0.05", "reduceOnly": "true", "newOrderRespType": "ACK"}
    )
    p = {
        "symbol": "BTCUSDT",
        "side": "SELL",
        "type": "STOP_MARKET",
        "stopPrice": stop,
        "workingType": "MARK_PRICE",
    }
    return fac.make_stop_action(payload={**p, **extra}, client_order_id=coid, priority=priority)


def tp_action(coid: str | None = None, stop: str = "66000", *, priority: int = 1):
    p = {
        "symbol": "BTCUSDT",
        "side": "SELL",
        "type": "TAKE_PROFIT_MARKET",
        "stopPrice": stop,
        "closePosition": "true",
        "workingType": "MARK_PRICE",
    }
    return fac.make_tp_action(payload=p, client_order_id=coid, priority=priority)


def cancel_action(coid: str = "ct-old", *, priority: int = 1):
    p = {"symbol": "BTCUSDT", "origClientOrderId": coid}
    return fac.make_action(
        dm.ActionKind.CANCEL_ORDER, payload=p, replaces_client_order_id=coid, priority=priority
    )


def leverage_action(action_id: str | None = "leverage:BTCUSDT", lev: str = "20"):
    return dm.ExecutionAction(
        dm.ActionKind.SET_LEVERAGE,
        "BTCUSDT",
        {"symbol": "BTCUSDT", "leverage": lev},
        None,
        None,
        0,
        action_id=action_id,
    )


def margin_action(action_id: str = "margin:BTCUSDT", mode: str = "ISOLATED"):
    return dm.ExecutionAction(
        dm.ActionKind.SET_MARGIN_TYPE,
        "BTCUSDT",
        {"symbol": "BTCUSDT", "marginType": mode},
        None,
        None,
        0,
        action_id=action_id,
    )


def plan_of(
    *actions: dm.ExecutionAction, account_id: str = "copyc1", operation_id: str | None = None
):
    return dm.ExecutionPlan(account_id, None, list(actions), operation_id=operation_id)


def with_dependency(action: dm.ExecutionAction, action_id: str) -> dm.ExecutionAction:
    return dataclasses.replace(action, depends_on_action_id=action_id)


class SimpleOrder:
    def __init__(self, coid: str, status: str, executed_qty: str = "0"):
        self.client_order_id, self.status, self.executed_qty = coid, status, D(executed_qty)


class SimpleMarketPosition:
    def __init__(self, amount: str, position_side: str = "BOTH"):
        self.symbol, self.position_side, self.position_amt = (
            "BTCUSDT",
            dm.PosSide(position_side),
            D(amount),
        )


class SimplePosition:
    def __init__(self, leverage: int, symbol: str = "BTCUSDT", margin_type: str = "cross"):
        self.leverage, self.symbol, self.margin_type = leverage, symbol, margin_type
        self.position_side, self.position_amt = dm.PosSide.BOTH, D(0)


class JournalClient:
    def __init__(self, *, record_account: bool = False):
        self.record_account, self.place_calls, self.place_timeout, self.query_found = (
            record_account,
            0,
            False,
            False,
        )
        self.placed, self.canceled, self.leverage_calls, self.margin_calls = [], [], [], []
        self.open_orders_result, self.positions_result = [], []
        self.query_results, self.history_results = {}, {}
        self.risk_error = self.place_error = self.query_error = self.history_error = self.script = (
            None
        )

    async def place_order(self, account_id: str, req: PlaceOrderRequest):
        self.place_calls += 1
        if self.script is not None:
            self.placed.append((account_id, req) if self.record_account else req)
            return await self.script(account_id, req, self.place_calls)
        if self.place_timeout:
            self.place_timeout = False
            raise TimeoutError
        if self.place_error is not None:
            err, self.place_error = self.place_error, None
            raise err
        self.placed.append((account_id, req) if self.record_account else req)
        return SimpleOrder(req.new_client_order_id or "", "FILLED")

    async def cancel_order(self, _aid, _sym, *, orig_client_order_id=None, order_id=None):
        del order_id
        self.canceled.append(orig_client_order_id)
        return SimpleOrder(orig_client_order_id or "", "CANCELED")

    async def set_leverage(self, _aid, symbol, leverage):
        self.leverage_calls.append((symbol, leverage))

    async def set_margin_type(self, _aid, symbol, margin_type):
        self.margin_calls.append((symbol, margin_type))
        for row in self.positions_result:
            if row.symbol == symbol:
                row.margin_type = margin_type

    async def open_orders(self, _aid, symbol=None):
        del symbol
        return self.open_orders_result

    async def position_risk(self, _aid, symbol=None):
        del symbol
        if self.risk_error is not None:
            raise self.risk_error
        return self.positions_result

    async def query_order(self, _aid, _sym, *, orig_client_order_id=None, order_id=None):
        del order_id
        if self.query_error is not None:
            raise self.query_error
        if orig_client_order_id in self.query_results:
            return self.query_results[orig_client_order_id]
        if self.query_found:
            return SimpleOrder(orig_client_order_id or "", "FILLED")
        for item in self.placed:
            req = item[1] if self.record_account else item
            if req.new_client_order_id == orig_client_order_id:
                return SimpleOrder(orig_client_order_id or "", "NEW")
        return None

    async def query_order_history(self, aid, sym, *, orig_client_order_id):
        if self.history_error is not None:
            raise self.history_error
        if self.history_results:
            return self.history_results.get(orig_client_order_id)
        if self.record_account:
            return await self.query_order(aid, sym, orig_client_order_id=orig_client_order_id)
        return None


class FakeOrder:
    def __init__(self, type_, stop_price, key, coid="ct-stop", status="NEW", ut=1, qty=D("0.05")):
        self.type, self.stop_price, self.symbol, self.position_side = (
            type_,
            stop_price,
            key.symbol,
            key.pos_side,
        )
        self.client_order_id, self.status, self.order_id, self.update_time = coid, status, 5, ut
        self.close_position = type_ in {"STOP_MARKET", "TAKE_PROFIT_MARKET"}
        self.reduce_only, self.side, self.working_type = (
            not self.close_position,
            dm.Side.SELL,
            "MARK_PRICE",
        )
        self.orig_qty = D(0) if self.close_position else qty

    def model_dump(self) -> dict[str, Any]:
        return {"coid": self.client_order_id}


class FakePlaced:
    def __init__(self, req: Any):
        self.client_order_id = req.new_client_order_id if req else "ct-x"
        self.status = "NEW"


class FakePosition:
    def __init__(self, key: dm.PositionKey, v: dict[str, Any]):
        self.symbol, self.position_amt = key.symbol, v["qty"]
        self.entry_price, self.mark_price = v.get("entry", D(65000)), D(65000)
        self.leverage, self.liquidation_price = str(v.get("leverage", 20)), D(30000)
        self.position_side, self.un_realized_profit = key.pos_side, D(0)
        self.margin_type = v.get("margin_type", "cross")
        iso = (
            abs(self.position_amt) * self.entry_price / D(max(int(self.leverage), 1))
            if str(self.margin_type).upper() == "ISOLATED"
            else D(0)
        )
        self.isolated_margin = v.get("isolated_margin", iso)


class RoutingClient:
    def __init__(self, available: str = "1000"):
        self.available, self.flat_leverage = D(available), 20
        self.positions: dict[dm.PositionKey, dict[str, Any]] = {}
        self.placed, self.leverage_calls, self.margin_type_calls = [], [], []
        self.flat_margin_types: dict[str, str] = {}
        self.query_results: dict[str, Any] = {}

    async def balance(self, _aid: str):
        return [SimpleNamespace(asset="USDT", available_balance=self.available)]

    async def position_risk(self, _aid: str, symbol: str | None = None):
        rows = [
            FakePosition(k, v)
            for k, v in self.positions.items()
            if symbol is None or k.symbol == symbol
        ]
        if (symbol is None or symbol == "BTCUSDT") and not any(r.symbol == "BTCUSDT" for r in rows):
            meta = {
                "qty": D(0),
                "leverage": self.flat_leverage,
                "margin_type": self.flat_margin_types.get("BTCUSDT", "cross"),
            }
            rows.append(FakePosition(dm.PositionKey("BTCUSDT"), meta))
        return rows

    async def open_orders(self, _aid: str, symbol: str | None = None):
        del symbol
        mapping = (
            ("stop", "STOP_MARKET"),
            ("tp", "TAKE_PROFIT_MARKET"),
            ("stop_limit", "STOP"),
            ("tp_limit", "TAKE_PROFIT"),
        )
        return [
            FakeOrder(otype, v[attr], k, qty=abs(v["qty"]))
            for k, v in self.positions.items()
            for attr, otype in mapping
            if v.get(attr) is not None
        ]

    async def place_order(self, _aid: str, req: Any):
        self.placed.append(req.to_params())
        return FakePlaced(req)

    async def cancel_order(self, _aid, _sym, *, orig_client_order_id=None, order_id=None):
        del orig_client_order_id, order_id
        return FakePlaced(None)

    async def set_leverage(self, _aid: str, symbol: str, leverage: int):
        self.leverage_calls.append((symbol, leverage))

    async def set_margin_type(self, _aid: str, symbol: str, margin_type: str):
        self.margin_type_calls.append((symbol, margin_type))
        self.flat_margin_types[symbol] = margin_type
        for k, v in self.positions.items():
            if k.symbol == symbol:
                v["margin_type"] = margin_type

    async def query_order(self, _aid, _sym, *, orig_client_order_id=None, order_id=None):
        del order_id
        if orig_client_order_id in self.query_results:
            return self.query_results[orig_client_order_id]
        for params in self.placed:
            if params.get("newClientOrderId") == orig_client_order_id:
                placed = FakePlaced(None)
                placed.client_order_id = orig_client_order_id
                return placed
        return None

    async def query_order_history(self, aid, sym, *, orig_client_order_id):
        return await self.query_order(aid, sym, orig_client_order_id=orig_client_order_id)


class StatefulRoutingClient(RoutingClient):
    def __init__(self, available: str = "1000"):
        super().__init__(available)
        self._stops: dict[str, FakeOrder] = {}

    async def open_orders(self, aid: str, symbol: str | None = None):
        orders = list(self._stops.values())
        if not orders:
            orders = await super().open_orders(aid, symbol)
            for order in orders:
                self._stops[order.client_order_id] = order
        return [o for o in orders if symbol is None or o.symbol == symbol]

    async def place_order(self, _aid: str, req: Any):
        params = req.to_params()
        self.placed.append(params)
        res, key = FakePlaced(req), dm.PositionKey(params["symbol"])
        if params["type"] == "MARKET":
            qty = D(params["quantity"])
            res.status, res.executed_qty = "FILLED", qty
            pos = self.positions.setdefault(
                key, {"qty": D(0), "entry": D("65000"), "leverage": 20, "margin_type": "cross"}
            )
            pos["qty"] = pos["qty"] + (qty if params["side"] == "BUY" else -qty)
        elif params["type"] == "STOP_MARKET":
            coid = req.new_client_order_id
            qty = abs(self.positions.get(key, {}).get("qty", D(0)))
            self._stops[coid] = FakeOrder(
                "STOP_MARKET", D(params["stopPrice"]), key, coid=coid, qty=qty
            )
        return res

    async def cancel_order(self, _aid, _sym, *, orig_client_order_id=None, order_id=None):
        del order_id
        if orig_client_order_id:
            self._stops.pop(orig_client_order_id, None)
        res = FakePlaced(None)
        res.status = "CANCELED"
        return res


class FakeLevClient:
    def __init__(self, **kw: Any) -> None:
        self.account_max = kw.get("account_max", 200)
        self.reject_first_post = kw.get("reject_first_post", False)
        self.timeout_first_post = kw.get("timeout_first_post", False)
        self.risk_leverages = kw.get("risk_leverages")
        self.risk_error, self.bracket_error = (
            kw.get("risk_error", False),
            kw.get("bracket_error", False),
        )
        self.bracket_calls: list[tuple[str, str]] = []
        self.set_calls: list[tuple[str, str, int]] = []
        self._posts = 0

    async def set_leverage(self, account_id: str, symbol: str, leverage: int) -> None:
        self._posts += 1
        if self.reject_first_post and self._posts == 1:
            raise AsterError(-4028, "invalid leverage")
        if self.timeout_first_post and self._posts == 1:
            raise TimeoutError
        self.set_calls.append((account_id, symbol, leverage))

    async def position_risk(self, _aid: str, symbol: str | None = None):
        if self.risk_error:
            raise AsterError(-1000, "Unknown", http_status=503)
        levs = self.risk_leverages if self.risk_leverages is not None else [self.account_max]
        return [
            SimpleNamespace(symbol=symbol or "BTCUSDT", position_amt=0, leverage=lev)
            for lev in levs
        ]

    async def leverage_bracket(self, account_id: str, symbol: str):
        self.bracket_calls.append((account_id, symbol))
        if self.bracket_error:
            raise AsterError(-1000, "System error")
        return LeverageBracketResponse.model_validate(
            {"symbol": symbol, "brackets": [{"bracket": 1, "initialLeverage": self.account_max}]}
        )


def make_lev_manager(
    clients: dict[str, Any], *, concurrency: int = 2, **kw: Any
) -> LeverageManager:
    return LeverageManager(
        client_for=lambda aid: clients[aid],
        symbols=kw.pop("symbols", ["BTCUSDT", "ETHUSDT"]),
        accounts=kw.pop("accounts", lambda: []),
        catalog_account="main",
        concurrency=concurrency,
        pacing_s=0.0,
        **kw,
    )


def master_state(
    qty: D = D("1"), stop: D | None = D(64500), leverage: int = 20, entry: D = D(65000)
) -> MasterState:
    key = dm.PositionKey("BTCUSDT")
    pos = dm.PositionState(key, qty, entry, leverage, D(65000), D(30000), margin_type="CROSSED")
    if stop is not None:
        pos.stop = dm.ProtectiveOrder(
            "m-stop", 1, "STOP_MARKET", dm.Side.SELL, stop, True, False, "MARK_PRICE"
        )
    return MasterState(D(100000), {key: pos} if (qty != 0 or stop is not None) else {})


def delta_of(state: MasterState) -> MasterDelta:
    return MasterDelta(frozenset({k.symbol for k in state.positions}), state)


async def build_journal_env(db: Database):
    client, cmds, links, settings = (
        JournalClient(),
        repos.CommandRepo(db),
        repos.OrderLinkRepo(db),
        repos.SettingsRepo(db),
    )
    return (
        Executor(lambda _aid: client, cmds, links, {}, settings=settings),
        client,
        cmds,
        links,
        settings,
    )


async def build_coordinator_env(db: Database, *, n_followers: int = 4):
    followers = []
    for i in range(1, n_followers + 1):
        aid = f"copyc{i}"
        await repos.AccountRepo(db).upsert(aid, "follower", aid, f"0x{aid}")
        await repos.SettingsRepo(db).upsert_policy(dm.RiskPolicy(D("0.01"), 20, D("0.01")), aid)
        followers.append(FollowerRuntime(aid, RoutingClient(), None))
    cmds, trades = repos.CommandRepo(db), repos.CopyTradeRepo(db)
    links, settings = repos.OrderLinkRepo(db), repos.SettingsRepo(db)
    registry = FollowerRegistry(followers)
    routing_app = App.__new__(App)
    routing_app.follower_registry, routing_app.master_client = registry, RoutingClient()
    executor = Executor(routing_app._client_for, cmds, links, {}, settings=settings)
    notifications: list[str] = []

    async def notify(text: str) -> None:
        notifications.append(text)

    coord = Coordinator(
        registry,
        settings,
        executor,
        trades,
        links,
        filters_provider,
        settings,
        ["BTCUSDT", "ETHUSDT"],
        D("0.001"),
        "MARK_PRICE",
        on_notify=notify,
    )
    return coord, followers, db, notifications


async def build_recon_env(db: Database):
    coord, followers, _, _ = await build_coordinator_env(db, n_followers=1)
    return Reconciler(coord), followers[0], db
