"""In-memory Aster V3 surface for end-to-end tests. No HTTP."""

from __future__ import annotations

import asyncio
import time
from dataclasses import dataclass
from decimal import Decimal
from typing import Any

from copytradeaster.aster.models import BalanceDTO, ExchangeInfo, PositionDTO
from copytradeaster.aster.trading_api import AsterError
from copytradeaster.domain.models import PosSide, Side, SymbolFilters
from copytradeaster.master.projector import MasterDelta, MasterProjector
from copytradeaster.storage.database import Database
from copytradeaster.storage.repositories import (
    CommandRepo,
    CopyTradeRepo,
    MasterEventRepo,
    OrderLinkRepo,
    SettingsRepo,
    SyncBasisRepo,
)
from copytradeaster.trading.coordinator import Coordinator, FollowerRuntime
from copytradeaster.trading.executor import Executor
from tests.support.factories import make_balance_dto, make_position

D = Decimal
CONDITIONAL_TYPES = {"STOP_MARKET", "STOP", "TAKE_PROFIT_MARKET", "TAKE_PROFIT"}
_EV_A = {"s": "BTCUSDT", "c": "coid-1", "S": "BUY", "o": "MARKET", "ot": "MARKET", "q": "1"}
_EV_B = {"p": "0", "ap": "0", "sp": "0", "x": "NEW", "X": "NEW", "i": 100, "l": "0", "z": "0"}
_EV_C = {"L": "0", "N": "USDT", "n": "0", "R": False, "wt": "MARK_PRICE", "ps": "BOTH", "rp": "0"}
_ORDER_EVENT_BASE: dict[str, Any] = {**_EV_A, **_EV_B, **_EV_C}


class InjectedFailure(Exception):
    """Simulates transport-level failure (503/timeout)."""


@dataclass(slots=True)
class FakeOrder:
    symbol: str
    side: Side
    type: str
    orig_qty: Decimal
    price: Decimal = D(0)
    stop_price: Decimal = D(0)
    avg_price: Decimal = D(0)
    executed_qty: Decimal = D(0)
    status: str = "NEW"
    reduce_only: bool = False
    close_position: bool = False
    position_side: PosSide = PosSide.BOTH
    working_type: str = "MARK_PRICE"
    client_order_id: str = ""
    order_id: int = 0
    update_time: int = 0
    update_seq: int = 0

    def touch(self, seq: int) -> None:
        self.update_seq = self.update_time = seq

    def model_dump(self) -> dict[str, str]:
        return {"clientOrderId": self.client_order_id}


def btc_filters(step: str = "0.001", tick: str = "0.1", min_qty: str = "0.001") -> SymbolFilters:
    return SymbolFilters("BTCUSDT", D(tick), D(step), D(min_qty), D(1000), D(120), D(5))


def _order_ev(e_default: int, t_val: int, extra: dict[str, Any], ov: dict[str, Any]) -> dict:
    body = {**_ORDER_EVENT_BASE, **extra, **ov}
    return {"e": "ORDER_TRADE_UPDATE", "E": body.get("E", e_default), "T": t_val, "o": body}


def order_trade(**o: Any) -> dict[str, Any]:
    return _order_ev(1000, 999, {}, o)


def stop_new(**o: Any) -> dict[str, Any]:
    extra = {"c": "m-stop", "S": "SELL", "o": "STOP_MARKET", "ot": "STOP_MARKET"}
    return _order_ev(1100, 1099, {**extra, "sp": "64500", "i": 101, "R": True}, o)


def tp_new(**o: Any) -> dict[str, Any]:
    extra = {"c": "m-tp", "S": "SELL", "o": "TAKE_PROFIT_MARKET", "ot": "TAKE_PROFIT_MARKET"}
    return _order_ev(1100, 1099, {**extra, "sp": "70000", "i": 300, "R": True}, o)


def build_e2e_stack(
    db: Database,
    exchange: Any,
    fids: list[str],
    *,
    symbols: list[str] | None = None,
    execution_mode: str = "REAL",
    with_on_confirmed: bool = False,
    master_client: Any = None,
    deltas: list[MasterDelta] | None = None,
) -> tuple[MasterProjector, Coordinator]:
    followers = [
        FollowerRuntime(fid, exchange, None, execution_mode=execution_mode) for fid in fids
    ]
    settings = SettingsRepo(db)
    on_conf = (
        (lambda aid, act: coordinator.on_command_confirmed(aid, act)) if with_on_confirmed else None
    )
    executor = Executor(
        lambda _aid: exchange,
        CommandRepo(db),
        OrderLinkRepo(db),
        {},
        settings=settings,
        on_confirmed=on_conf,
    )
    coordinator = Coordinator(
        followers=followers,
        settings=settings,
        executor=executor,
        trades=CopyTradeRepo(db),
        links=OrderLinkRepo(db),
        filters_provider=lambda: {"BTCUSDT": btc_filters()},
        app_flags=settings,
        symbol_whitelist=symbols or ["BTCUSDT"],
        fee_buffer_pct=D("0.001"),
        working_type="MARK_PRICE",
        basis=SyncBasisRepo(db),
    )
    mc = exchange if master_client is None else master_client

    async def on_delta(delta: MasterDelta) -> None:
        if deltas is not None:
            deltas.append(delta)
        kw = {"target_state": delta.state} if master_client is not None else {}
        await projector.refresh_mark_prices(mc, "main", delta.changed_symbols, **kw)
        await coordinator.on_master_delta(delta)

    projector = MasterProjector(
        MasterEventRepo(db), CopyTradeRepo(db), OrderLinkRepo(db), settings, on_delta
    )
    return projector, coordinator


class FakeAster:
    def __init__(self, fill_price: Decimal | None = None) -> None:
        self.fill_price = self.price = D("65000") if fill_price is None else fill_price
        self.balances: dict[str, Decimal] = {}
        self.positions: dict[tuple[str, str], Decimal] = {}
        self.entry_prices: dict[tuple[str, str], Decimal] = {}
        self.leverages: dict[str, int] = {}
        self.margin_types: dict[tuple[str, str], str] = {}
        self.orders: dict[str, FakeOrder] = {}
        self.open_order_coids: dict[str, set[str]] = {}
        self._seq, self._lock = 0, asyncio.Lock()
        self.fail_next: dict[str, str | None] = {}
        self.fail_order_types: dict[tuple[str, str], int] = {}
        self.placed_log: list[tuple[str, str]] = []
        self.canceled_log: list[tuple[str, str]] = []
        self.partial_market_fill_ratio: Decimal | None = None

    def add_account(self, account_id: str, usdt: Decimal) -> None:
        self.balances[account_id] = usdt
        self.leverages.setdefault(account_id, 20)

    @staticmethod
    def _k(account_id: str, coid: str) -> str:
        return f"{account_id}|{coid}"

    def set_price(self, price: Decimal) -> list[FakeOrder]:
        self.price, triggered = price, []
        for key, order in self.orders.items():
            if order.status != "NEW" or order.type not in CONDITIONAL_TYPES:
                continue
            account = key.split("|", 1)[0]
            qty = self.positions.get((account, f"{order.symbol}:{order.position_side.value}"), D(0))
            if qty == 0:
                order.status = "EXPIRED"
                self.open_order_coids.get(account, set()).discard(order.client_order_id)
                continue
            hit_sell, hit_buy = (
                qty > 0 and order.side == Side.SELL,
                qty < 0 and order.side == Side.BUY,
            )
            is_stop = order.type in {"STOP_MARKET", "STOP"}
            trigger = (
                (hit_sell and price <= order.stop_price) or (hit_buy and price >= order.stop_price)
                if is_stop
                else (hit_sell and price >= order.stop_price)
                or (hit_buy and price <= order.stop_price)
            )
            if trigger:
                self._fill_order(key, order, price)
                triggered.append(order)
        return triggered

    def _position_sign(self, account_id: str, symbol: str) -> int:
        qty = self.positions.get((account_id, f"{symbol}:BOTH"), D(0))
        return 1 if qty > 0 else (-1 if qty < 0 else 0)

    def _fill_order(self, key: str, order: FakeOrder, price: Decimal) -> None:
        account = key.split("|", 1)[0]
        pk = (account, f"{order.symbol}:{order.position_side.value}")
        old = self.positions.get(pk, D(0))
        fill_qty = abs(old) if order.close_position else order.orig_qty
        signed_delta = fill_qty * (1 if order.side == Side.BUY else -1)
        closes = old != 0 and old * signed_delta < 0
        if order.type in CONDITIONAL_TYPES and not closes:
            order.status = "EXPIRED"
            return
        if (
            closes
            and abs(signed_delta) > abs(old)
            and (order.position_side != PosSide.BOTH or order.reduce_only or order.close_position)
        ):
            if order.position_side != PosSide.BOTH and not order.close_position:
                order.status = "EXPIRED"
                return
            signed_delta, fill_qty = -old, abs(old)
        order.status, order.executed_qty, order.avg_price = "FILLED", fill_qty, price
        new_qty = old + signed_delta
        if new_qty == 0:
            self.positions.pop(pk, None)
            self.entry_prices.pop(pk, None)
            self._expire_conditionals(account, order.symbol, order.position_side, except_=order)
            return
        if old != 0 and new_qty * old < 0:
            self.entry_prices[pk] = price
        elif abs(new_qty) > abs(old):
            ep_old = self.entry_prices.get(pk, price)
            self.entry_prices[pk] = (abs(old) * ep_old + abs(signed_delta) * price) / (
                abs(old) + abs(signed_delta)
            )
        self.positions[pk] = new_qty

    def _expire_conditionals(
        self, account_id: str, symbol: str, pos_side: PosSide, *, except_: FakeOrder
    ) -> None:
        prefix = f"{account_id}|"
        for key, cand in self.orders.items():
            if (
                cand is not except_
                and key.startswith(prefix)
                and cand.symbol == symbol
                and cand.position_side == pos_side
                and cand.status == "NEW"
                and cand.type in CONDITIONAL_TYPES
            ):
                cand.status = "EXPIRED"

    def next_coid(self) -> str:
        self._seq += 1
        return f"fake-{self._seq}"

    def trigger_stop_fill(self, account_id: str) -> None:
        prefix = f"{account_id}|"
        for key, order in list(self.orders.items()):
            if (
                key.startswith(prefix)
                and order.status == "NEW"
                and order.type in {"STOP_MARKET", "STOP"}
            ):
                self._fill_order(key, order, order.stop_price)

    def _consume_failure(self, account_id: str) -> str | None:
        failure = self.fail_next.get(account_id)
        if failure is not None:
            self.fail_next[account_id] = None
        return failure

    async def server_time(self) -> int:
        return int(time.time() * 1000)

    async def exchange_info(self, force: bool = False) -> ExchangeInfo:
        del force
        lot = {"minQty": "0.001", "stepSize": "0.001"}
        filters = [
            {"filterType": "PRICE_FILTER", "tickSize": "0.1"},
            {"filterType": "LOT_SIZE", "maxQty": "1000", **lot},
            {"filterType": "MARKET_LOT_SIZE", "maxQty": "120", **lot},
            {"filterType": "MIN_NOTIONAL", "notional": "5"},
        ]
        sym = {
            "symbol": "BTCUSDT",
            "status": "TRADING",
            "contractType": "PERPETUAL",
            "triggerProtect": False,
            "filters": filters,
            "orderTypes": ["MARKET", "STOP_MARKET", "TAKE_PROFIT_MARKET"],
        }
        return ExchangeInfo.model_validate({"symbols": [sym], "rateLimits": []})

    async def balance(self, account_id: str) -> list[BalanceDTO]:
        bal = str(self.balances.get(account_id, D(1000)))
        return [
            make_balance_dto(
                balance=bal, crossWalletBalance=bal, availableBalance=bal, maxWithdrawAmount=bal
            )
        ]

    async def position_risk(self, account_id: str, symbol: str | None = None) -> list[PositionDTO]:
        out: list[PositionDTO] = []
        for (account, side_key), qty in self.positions.items():
            if account != account_id or qty == 0:
                continue
            sym, ps_raw = side_key.rsplit(":", 1)
            if symbol is not None and sym != symbol:
                continue
            entry = self.entry_prices.get((account, side_key), self.fill_price)
            lev = self.leverages.get(account, 20) or 20
            mt = self.margin_types.get((account_id, sym), "cross")
            liq = (entry * (D(1) - (D(1) if qty > 0 else D(-1)) / D(lev))).quantize(D("0.1"))
            iso = abs(qty) * entry / D(lev) if mt.upper() == "ISOLATED" else D(0)
            row = make_position(
                sym,
                qty,
                entry_price=entry,
                mark_price=self.price,
                leverage=lev,
                liquidation_price=liq if liq > 0 else D(0),
                margin_type=mt,
                position_side=ps_raw,
            )
            row.isolated_margin = iso
            out.append(row)
        if (symbol is None or symbol == "BTCUSDT") and not any(
            r.symbol == "BTCUSDT" and r.position_side == PosSide.BOTH for r in out
        ):
            flat = make_position(
                "BTCUSDT",
                "0",
                mark_price=self.price,
                leverage=self.leverages.get(account_id, 20),
                margin_type=self.margin_types.get((account_id, "BTCUSDT"), "cross"),
            )
            flat.isolated_margin = D(0)
            out.append(flat)
        return out

    async def open_orders(self, account_id: str, symbol: str | None = None) -> list[FakeOrder]:
        prefix = f"{account_id}|"
        return sorted(
            [
                o
                for k, o in self.orders.items()
                if k.startswith(prefix)
                and o.status == "NEW"
                and (symbol is None or o.symbol == symbol)
            ],
            key=lambda o: o.update_seq,
        )

    async def query_order(
        self,
        account_id: str,
        symbol: str,
        *,
        orig_client_order_id: str | None = None,
        order_id: int | None = None,
    ) -> FakeOrder | None:
        del symbol, order_id
        return (
            None
            if orig_client_order_id is None
            else self.orders.get(self._k(account_id, orig_client_order_id))
        )

    async def all_orders(
        self, account_id: str, symbol: str, *, limit: int = 1000
    ) -> list[FakeOrder]:
        prefix = f"{account_id}|"
        rows = [o for k, o in self.orders.items() if k.startswith(prefix) and o.symbol == symbol]
        return sorted(rows, key=lambda o: o.update_seq, reverse=True)[:limit]

    async def query_order_history(
        self, account_id: str, symbol: str, *, orig_client_order_id: str
    ) -> FakeOrder | None:
        order = self.orders.get(self._k(account_id, orig_client_order_id))
        return order if order is not None and order.symbol == symbol else None

    async def place_order(self, account_id: str, req: Any) -> FakeOrder:
        fkey = (account_id, req.type)
        if (remaining := self.fail_order_types.get(fkey, 0)) > 0:
            self.fail_order_types[fkey] = remaining - 1
            raise AsterError(-2019, f"injected {req.type} failure")
        failure = self._consume_failure(account_id)
        if failure == "timeout":
            raise TimeoutError
        if failure == "503":
            raise AsterError(-1000, "Unknown error, please check your request.", http_status=503)
        if failure == "-2019":
            raise AsterError(-2019, "Margin is insufficient.")
        if req.close_position and (
            req.type not in {"STOP_MARKET", "TAKE_PROFIT_MARKET"}
            or req.quantity is not None
            or req.reduce_only
        ):
            raise AsterError(-1102, "closePosition is incompatible with quantity/reduceOnly")
        if req.position_side != PosSide.BOTH and req.reduce_only:
            raise AsterError(-1106, "reduceOnly is not accepted in Hedge Mode")
        if req.type == "MARKET" and (req.quantity is None or req.quantity <= 0):
            raise AsterError(-1102, "quantity is mandatory for MARKET")
        if (
            req.type in CONDITIONAL_TYPES
            and not req.close_position
            and (req.quantity is None or req.quantity <= 0)
        ):
            raise AsterError(-1102, "quantity is mandatory for fixed conditional")
        self._seq += 1
        order = FakeOrder(
            req.symbol,
            req.side,
            req.type,
            req.quantity or D(0),
            req.price or D(0),
            req.stop_price or D(0),
            reduce_only=req.reduce_only or req.close_position or req.type in CONDITIONAL_TYPES,
            close_position=req.close_position,
            position_side=req.position_side,
            working_type=req.working_type or "MARK_PRICE",
            client_order_id=req.new_client_order_id,
            order_id=self._seq,
            update_seq=self._seq,
        )
        key = self._k(account_id, req.new_client_order_id)
        if req.type == "MARKET":
            pk = (account_id, f"{req.symbol}:{req.position_side.value}")
            old = self.positions.get(pk, D(0))
            signed = order.orig_qty if order.side == Side.BUY else -order.orig_qty
            opens_hedge = (req.position_side, req.side) in {
                (PosSide.LONG, Side.BUY),
                (PosSide.SHORT, Side.SELL),
            }
            bad_red = old == 0 or old * signed >= 0 or abs(signed) > abs(old)
            if (
                (req.position_side != PosSide.BOTH or req.reduce_only)
                and not opens_hedge
                and bad_red
            ):
                raise AsterError(-2022, "ReduceOnly Order is rejected.")
            if self.partial_market_fill_ratio is not None:
                order.orig_qty *= min(max(self.partial_market_fill_ratio, D(0)), D(1))
            self._fill_order(key, order, self.fill_price)
            order.status = "FILLED"
            self.orders[key] = order
            self.placed_log.append((account_id, req.new_client_order_id))
            if failure == "503-after-fill":
                raise AsterError(-1000, "Unknown error after accepted MARKET.", http_status=503)
            return order
        self.orders[key] = order
        self.placed_log.append((account_id, req.new_client_order_id))
        return order

    async def cancel_order(
        self,
        account_id: str,
        symbol: str,
        *,
        orig_client_order_id: str | None = None,
        order_id: int | None = None,
    ) -> FakeOrder:
        del symbol, order_id
        order = self.orders.get(self._k(account_id, orig_client_order_id or ""))
        if order is None or order.status != "NEW":
            raise AsterError(-2011, "Unknown order sent.")
        order.status = "CANCELED"
        self.canceled_log.append((account_id, orig_client_order_id or ""))
        return order

    async def set_leverage(self, account_id: str, symbol: str, leverage: int) -> None:
        del symbol
        self.leverages[account_id] = leverage

    async def set_margin_type(self, account_id: str, symbol: str, margin_type: str) -> None:
        if any(
            acc == account_id and sk.startswith(f"{symbol}:") and qty != 0
            for (acc, sk), qty in self.positions.items()
        ):
            raise AsterError(-4048, "position exists")
        self.margin_types[(account_id, symbol)] = margin_type

    async def get_position_mode(self, account_id: str) -> bool:
        del account_id
        return False

    async def set_position_mode(self, account_id: str, dual: bool) -> None:
        del account_id, dual
