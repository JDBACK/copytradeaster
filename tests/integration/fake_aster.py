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
        self.symbol_leverages: dict[tuple[str, str], int] = {}
        self.max_leverages: dict[str, int] = {}
        self.symbol_prices: dict[str, Decimal] = {}
        self.extra_symbols: dict[str, SymbolFilters] = {}
        self.margin_types: dict[tuple[str, str], str] = {}
        self.extra_isolated_margins: dict[tuple[str, str], Decimal] = {}
        self.unrealized_profits: dict[tuple[str, str], Decimal] = {}
        self.deduct_used_margin: bool = False
        self.orders: dict[str, FakeOrder] = {}
        self.open_order_coids: dict[str, set[str]] = {}
        self._seq, self._lock = 0, asyncio.Lock()
        self.fail_next: dict[str, str | None] = {}
        self.fail_order_types: dict[tuple[str, str], int] = {}
        self.placed_log: list[tuple[str, str]] = []
        self.canceled_log: list[tuple[str, str]] = []
        self.margin_adjust_log: list[tuple[str, str, Decimal, bool, str | None]] = []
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
            self.extra_isolated_margins.pop(pk, None)
            self.unrealized_profits.pop(pk, None)
            self._expire_conditionals(account, order.symbol, order.position_side, except_=order)
            return
        if old != 0 and new_qty * old < 0:
            self.entry_prices[pk] = price
            self.extra_isolated_margins.pop(pk, None)
            self.unrealized_profits.pop(pk, None)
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
        symbols_payload = [sym]
        for extra_sym, flt in self.extra_symbols.items():
            if extra_sym == "BTCUSDT":
                continue
            symbols_payload.append(
                {
                    "symbol": extra_sym,
                    "status": "TRADING",
                    "contractType": "PERPETUAL",
                    "triggerProtect": False,
                    "filters": [
                        {"filterType": "PRICE_FILTER", "tickSize": format(flt.tick_size, "f")},
                        {
                            "filterType": "LOT_SIZE",
                            "minQty": format(flt.min_qty, "f"),
                            "maxQty": format(flt.max_qty, "f"),
                            "stepSize": format(flt.step_size, "f"),
                        },
                        {
                            "filterType": "MARKET_LOT_SIZE",
                            "minQty": format(flt.min_qty, "f"),
                            "maxQty": format(flt.market_max_qty, "f"),
                            "stepSize": format(flt.step_size, "f"),
                        },
                        {"filterType": "MIN_NOTIONAL", "notional": format(flt.min_notional, "f")},
                    ],
                    "orderTypes": ["MARKET", "STOP_MARKET", "TAKE_PROFIT_MARKET"],
                }
            )
        return ExchangeInfo.model_validate({"symbols": symbols_payload, "rateLimits": []})

    def _used_margin(self, account_id: str) -> Decimal:
        used = D(0)
        for (account, side_key), qty in self.positions.items():
            if account != account_id or qty == 0:
                continue
            sym = side_key.rsplit(":", 1)[0]
            margin_type = self.margin_types.get((account_id, sym), "cross")
            extra = self.extra_isolated_margins.get((account, side_key), D(0))
            if extra > 0:
                used += extra
            if self.deduct_used_margin:
                entry = self.entry_prices.get(
                    (account, side_key), self.symbol_prices.get(sym, self.fill_price)
                )
                lev = self.symbol_leverages.get((account, sym), self.leverages.get(account, 20))
                if margin_type.upper() == "ISOLATED" or lev > 0:
                    used += abs(qty) * entry / D(max(lev, 1))
        return used

    async def balance(self, account_id: str) -> list[BalanceDTO]:
        bal_dec = self.balances.get(account_id, D(1000))
        avail_dec = max(D(0), bal_dec - self._used_margin(account_id))
        bal, avail = str(bal_dec), str(avail_dec)
        return [
            make_balance_dto(
                balance=bal, crossWalletBalance=bal, availableBalance=avail, maxWithdrawAmount=avail
            )
        ]

    async def position_risk(self, account_id: str, symbol: str | None = None) -> list[PositionDTO]:
        out: list[PositionDTO] = []
        present_symbols: set[str] = set()
        for (account, side_key), qty in self.positions.items():
            if account != account_id or qty == 0:
                continue
            sym, ps_raw = side_key.rsplit(":", 1)
            if symbol is not None and sym != symbol:
                continue
            present_symbols.add(sym)
            sym_price = self.symbol_prices.get(sym, self.price)
            entry = self.entry_prices.get((account, side_key), sym_price)
            lev = self.symbol_leverages.get((account, sym), self.leverages.get(account, 20)) or 20
            mt = self.margin_types.get((account_id, sym), "cross")
            side_sign = D(1) if qty > 0 else D(-1)
            extra_iso = self.extra_isolated_margins.get((account, side_key), D(0))
            un_pnl = self.unrealized_profits.get((account, side_key), D(0))
            iso_wallet = abs(qty) * entry / D(lev) + extra_iso if mt.upper() == "ISOLATED" else D(0)
            iso_margin = iso_wallet + un_pnl if mt.upper() == "ISOLATED" else D(0)
            if mt.upper() == "ISOLATED" and iso_wallet > 0:
                liq = (entry - side_sign * (iso_wallet / abs(qty))).quantize(D("0.1"))
            else:
                liq = (entry * (D(1) - side_sign / D(lev))).quantize(D("0.1"))
            row = make_position(
                sym,
                qty,
                entry_price=entry,
                mark_price=sym_price,
                leverage=lev,
                liquidation_price=liq if liq > 0 else D(0),
                margin_type=mt,
                position_side=ps_raw,
                unrealized_profit=un_pnl,
            )
            row.isolated_margin = iso_margin
            row.isolated_wallet = iso_wallet
            out.append(row)
        flat_candidates = {"BTCUSDT"}
        for acct, s in self.margin_types:
            if acct == account_id:
                flat_candidates.add(s)
        for acct, s in self.symbol_leverages:
            if acct == account_id:
                flat_candidates.add(s)
        for flat_sym in sorted(flat_candidates):
            if (symbol is not None and flat_sym != symbol) or flat_sym in present_symbols:
                continue
            flat = make_position(
                flat_sym,
                "0",
                mark_price=self.symbol_prices.get(flat_sym, self.price),
                leverage=self.symbol_leverages.get(
                    (account_id, flat_sym), self.leverages.get(account_id, 20)
                ),
                margin_type=self.margin_types.get((account_id, flat_sym), "cross"),
            )
            flat.isolated_margin = D(0)
            flat.isolated_wallet = D(0)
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
            fill_px = self.symbol_prices.get(req.symbol, self.fill_price)
            self._fill_order(key, order, fill_px)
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
        self.leverages[account_id] = leverage
        self.symbol_leverages[(account_id, symbol)] = leverage

    async def leverage_bracket(self, account_id: str, symbol: str):
        del account_id
        from copytradeaster.aster.models import LeverageBracketResponse

        return LeverageBracketResponse.model_validate(
            {
                "symbol": symbol,
                "brackets": [
                    {"bracket": 1, "initialLeverage": self.max_leverages.get(symbol, 100)}
                ],
            }
        )

    async def set_margin_type(self, account_id: str, symbol: str, margin_type: str) -> None:
        if any(
            acc == account_id and sk.startswith(f"{symbol}:") and qty != 0
            for (acc, sk), qty in self.positions.items()
        ):
            raise AsterError(-4048, "position exists")
        self.margin_types[(account_id, symbol)] = margin_type

    async def modify_position_margin(
        self,
        account_id: str,
        symbol: str,
        amount: Decimal,
        *,
        add: bool,
        position_side: PosSide | str | None = None,
    ) -> dict:
        failure = self._consume_failure(account_id)
        if failure == "timeout":
            raise TimeoutError
        if failure == "503":
            raise AsterError(-1000, "Unknown error, please check your request.", http_status=503)
        if failure == "-2019":
            raise AsterError(-2019, "Margin is insufficient.")
        normalized_symbol = str(symbol or "").strip().upper()
        amt = amount if isinstance(amount, Decimal) else Decimal(str(amount))
        if not amt.is_finite() or amt <= 0:
            raise AsterError(-1102, "amount must be positive")
        if position_side is None:
            ps, ps_str = PosSide.BOTH, None
        elif isinstance(position_side, PosSide):
            ps = position_side
            ps_str = ps.value if ps != PosSide.BOTH else None
        else:
            raw_ps = str(position_side).strip().upper()
            ps = PosSide(raw_ps) if raw_ps else PosSide.BOTH
            ps_str = ps.value if ps != PosSide.BOTH else None
        mode = self.margin_types.get((account_id, normalized_symbol), "cross")
        if mode.upper() != "ISOLATED":
            raise AsterError(-4048, "Position margin type is not ISOLATED.")
        pk = (account_id, f"{normalized_symbol}:{ps.value}")
        if self.positions.get(pk, D(0)) == 0:
            raise AsterError(-4050, "No open position for margin adjustment.")
        bal = self.balances.get(account_id, D(1000))
        available = max(D(0), bal - self._used_margin(account_id))
        if add:
            if amt > available:
                raise AsterError(-4050, "Cross balance insufficient.")
            self.extra_isolated_margins[pk] = self.extra_isolated_margins.get(pk, D(0)) + amt
        else:
            current_extra = self.extra_isolated_margins.get(pk, D(0))
            unpnl_loss = max(D(0), -self.unrealized_profits.get(pk, D(0)))
            withdrawable = max(D(0), current_extra - unpnl_loss)
            if amt > withdrawable:
                raise AsterError(-4051, "Isolated balance insufficient.")
            self.extra_isolated_margins[pk] = current_extra - amt
        self.margin_adjust_log.append((account_id, normalized_symbol, amt, add, ps_str))
        return {
            "amount": format(amt, "f"),
            "code": 200,
            "msg": "Successfully modify position margin.",
            "type": 1 if add else 2,
        }

    async def get_position_mode(self, account_id: str) -> bool:
        del account_id
        return False

    async def set_position_mode(self, account_id: str, dual: bool) -> None:
        del account_id, dual
