"""In-memory Aster V3 Futures simulator for SHADOW load-test follower accounts."""

from __future__ import annotations

import time
from collections import Counter
from dataclasses import dataclass
from decimal import Decimal

from copytradeaster.aster import requests as reqs
from copytradeaster.aster.models import BalanceDTO, ExchangeInfo, OrderDTO, PositionDTO
from copytradeaster.domain.models import PosSide, Side, normalize_margin_type

CONDITIONAL_TYPES = reqs.CONDITIONAL_ORDER_TYPES
_ZERO = Decimal(0)


def _build_exchange_info() -> ExchangeInfo:
    lot = {"minQty": "0.001", "maxQty": "1000", "stepSize": "0.001"}
    flts = [
        {"filterType": "PRICE_FILTER", "tickSize": "0.1"},
        {"filterType": "LOT_SIZE", **lot},
        {"filterType": "MARKET_LOT_SIZE", **lot, "maxQty": "120"},
        {"filterType": "MIN_NOTIONAL", "notional": "5"},
    ]
    row = {"symbol": "BTCUSDT", "status": "TRADING", "contractType": "PERPETUAL", "filters": flts}
    ots = ["MARKET", "STOP_MARKET", "TAKE_PROFIT_MARKET"]
    return ExchangeInfo.model_validate({"symbols": [row | {"orderTypes": ots}]})


def _validate_order_req(req: reqs.PlaceOrderRequest) -> None:
    bad_cp = req.type not in {"STOP_MARKET", "TAKE_PROFIT_MARKET"} or req.quantity is not None
    if req.close_position and (bad_cp or req.reduce_only):
        raise reqs.AsterError(-1102, "closePosition is incompatible with quantity/reduceOnly")
    if req.position_side != PosSide.BOTH and req.reduce_only:
        raise reqs.AsterError(-1106, "reduceOnly is not accepted in Hedge Mode")
    has_qty = req.quantity is not None and req.quantity > 0
    need_qty = req.type == "MARKET" or (req.type in CONDITIONAL_TYPES and not req.close_position)
    if not has_qty and need_qty:
        raise reqs.AsterError(-1102, f"quantity is mandatory for {req.type}")


@dataclass(slots=True)
class _ShadowPosition:
    symbol: str
    position_side: PosSide
    qty: Decimal = _ZERO
    entry_price: Decimal = _ZERO
    leverage: int = 20
    extra_isolated_margin: Decimal = _ZERO


class ShadowExchange:
    """Credential-free in-memory exchange adapter mirroring AsterClient for SHADOW followers."""

    def __init__(
        self,
        *,
        hedge: bool,
        initial_balance: Decimal = Decimal("1000"),
        fill_price: Decimal = Decimal("65000"),
        auto_trigger_conditionals: bool = True,
    ) -> None:
        self.hedge, self.initial_balance = hedge, initial_balance
        self.market_price, self.auto_trigger_conditionals = fill_price, auto_trigger_conditionals
        self.balances: dict[str, Decimal] = {}
        self._positions: dict[str, dict[tuple[str, PosSide], _ShadowPosition]] = {}
        self._orders: dict[str, dict[str, OrderDTO]] = {}
        self._open_orders: dict[str, dict[str, OrderDTO]] = {}
        self._order_seq = self._update_seq = self.signed_requests = 0
        self._leverage: dict[tuple[str, str], int] = {}
        self._margin_types: dict[str, dict[str, str]] = {}
        self.metrics: Counter[str] = Counter()
        self.partial_market_fill_ratio: Decimal | None = None

    def add_account(self, account_id: str, balance: Decimal | None = None) -> None:
        self.balances.setdefault(account_id, balance or self.initial_balance)

    def set_market_price(self, price: Decimal) -> None:
        if price > 0:
            self.market_price = price
            if self.auto_trigger_conditionals:
                self._trigger_conditionals()

    async def server_time(self) -> int:
        self.metrics["server_time"] += 1
        return int(time.time() * 1000)

    async def exchange_info(self, force: bool = False) -> ExchangeInfo:
        del force
        self.metrics["exchange_info"] += 1
        return _build_exchange_info()

    def _extra_isolated_margin(self, account_id: str) -> Decimal:
        return sum(
            (
                p.extra_isolated_margin
                for p in self._positions.get(account_id, {}).values()
                if p.qty and p.extra_isolated_margin > 0
            ),
            _ZERO,
        )

    async def balance(self, account_id: str) -> list[BalanceDTO]:
        self._ensure(account_id, "balance")
        bal = self.balances[account_id]
        avail = max(_ZERO, bal - self._extra_isolated_margin(account_id))
        row = {
            "asset": "USDT",
            "balance": bal,
            "crossWalletBalance": bal,
            "crossUnPnl": _ZERO,
            "availableBalance": avail,
            "maxWithdrawAmount": avail,
        }
        return [BalanceDTO.model_validate(row)]

    def _pos_dto(self, p: _ShadowPosition, mode: str) -> PositionDTO:
        is_iso = mode == "ISOLATED"
        lev = Decimal(max(1, p.leverage))
        iso = (
            abs(p.qty) * p.entry_price / lev + p.extra_isolated_margin
            if is_iso and p.qty
            else _ZERO
        )
        row = {"symbol": p.symbol, "positionAmt": p.qty, "entryPrice": p.entry_price}
        row |= {"markPrice": self.market_price, "leverage": p.leverage, "liquidationPrice": _ZERO}
        row |= {
            "marginType": "isolated" if is_iso else "cross",
            "isolatedMargin": iso,
            "isolatedWallet": iso,
        }
        row |= {"positionSide": p.position_side, "unRealizedProfit": _ZERO}
        return PositionDTO.model_validate(row)

    async def position_risk(self, account_id: str, symbol: str | None = None) -> list[PositionDTO]:
        self._ensure(account_id, "position_risk")
        out, present, margins = [], set(), self._margin_types.get(account_id, {})
        for p in self._positions.get(account_id, {}).values():
            if p.qty and (symbol is None or p.symbol == symbol):
                present.add(p.symbol)
                out.append(self._pos_dto(p, margins.get(p.symbol, "CROSSED")))
        # Emit flat rows for configured margin modes (matches Aster V3 positionRisk verification).
        sides = (PosSide.LONG, PosSide.SHORT) if self.hedge else (PosSide.BOTH,)
        for sym, mode in margins.items():
            if sym not in present and (symbol is None or sym == symbol):
                lev = self._leverage.get((account_id, sym), 20)
                out += [self._pos_dto(_ShadowPosition(sym, ps, leverage=lev), mode) for ps in sides]
        return sorted(out, key=lambda p: (p.symbol, p.position_side.value))

    async def open_orders(self, account_id: str, symbol: str | None = None) -> list[OrderDTO]:
        self._ensure(account_id, "open_orders")
        oo = self._open_orders.get(account_id, {}).values()
        sel = [o for o in oo if o.status == "NEW" and (symbol is None or o.symbol == symbol)]
        return [o.model_copy() for o in sorted(sel, key=lambda o: o.update_time)]

    def _find_order(
        self, aid: str, sym: str, coid: str | None, oid: int | None, open_only: bool = False
    ) -> OrderDTO | None:
        if coid is not None:
            o = self._orders.get(aid, {}).get(coid)
        elif oid is not None:
            pool = (self._open_orders if open_only else self._orders).get(aid, {})
            o = next((x for x in pool.values() if x.order_id == oid), None)
        else:
            return None
        return o if o is not None and o.symbol == sym else None

    async def query_order(
        self,
        account_id: str,
        symbol: str,
        *,
        orig_client_order_id: str | None = None,
        order_id: int | None = None,
    ) -> OrderDTO | None:
        self._ensure(account_id, "query_order")
        o = self._find_order(account_id, symbol, orig_client_order_id, order_id)
        return None if o is None else o.model_copy()

    async def all_orders(
        self, account_id: str, symbol: str, *, limit: int = 1000
    ) -> list[OrderDTO]:
        self._ensure(account_id, "all_orders")
        orders = [o for o in self._orders.get(account_id, {}).values() if o.symbol == symbol]
        orders.sort(key=lambda o: o.update_time, reverse=True)
        return [o.model_copy() for o in orders[:limit]]

    async def query_order_history(
        self, account_id: str, symbol: str, *, orig_client_order_id: str
    ) -> OrderDTO | None:
        self._ensure(account_id, "query_order_history")
        o = self._find_order(account_id, symbol, orig_client_order_id, None)
        return None if o is None else o.model_copy()

    async def place_order(self, account_id: str, req: reqs.PlaceOrderRequest) -> OrderDTO:
        self._ensure(account_id, "place_order")
        _validate_order_req(req)
        self._order_seq += 1
        self._update_seq += 1
        order = reqs.order_dto_from_request(
            req.symbol, req.new_client_order_id, req, self._order_seq, "NEW", self._update_seq, True
        )
        if req.type == "MARKET":
            pos = self._positions.get(account_id, {}).get((req.symbol, req.position_side))
            old = pos.qty if pos else _ZERO
            signed = order.orig_qty if req.side == Side.BUY else -order.orig_qty
            opens = (req.position_side == PosSide.LONG) == (req.side == Side.BUY)
            reducing = not opens if req.position_side != PosSide.BOTH else req.reduce_only
            if reducing and (old == 0 or old * signed >= 0 or abs(signed) > abs(old)):
                raise reqs.AsterError(-2022, "ReduceOnly Order is rejected.")
            if self.partial_market_fill_ratio is not None:
                order.orig_qty *= min(max(self.partial_market_fill_ratio, _ZERO), Decimal(1))
            self._fill_market(account_id, order, self.market_price)
        self._orders.setdefault(account_id, {})[order.client_order_id] = order
        if order.status == "NEW":
            self._open_orders.setdefault(account_id, {})[order.client_order_id] = order
        return order.model_copy()

    async def cancel_order(
        self,
        account_id: str,
        symbol: str,
        *,
        orig_client_order_id: str | None = None,
        order_id: int | None = None,
    ) -> OrderDTO:
        self._ensure(account_id, "cancel_order")
        order = self._find_order(account_id, symbol, orig_client_order_id, order_id, open_only=True)
        if order is None or order.status != "NEW":
            raise reqs.AsterError(-2011, "Unknown order sent.")
        self._update_seq += 1
        self._mark_terminal(account_id, order, "CANCELED")
        order.update_time = self._update_seq
        return order.model_copy()

    async def set_leverage(self, account_id: str, symbol: str, leverage: int) -> None:
        self._ensure(account_id, "set_leverage")
        self._leverage[(account_id, symbol)] = leverage
        for pos in self._positions.get(account_id, {}).values():
            if pos.symbol == symbol:
                pos.leverage = leverage

    async def set_margin_type(self, account_id: str, symbol: str, margin_type: str) -> None:
        self._ensure(account_id)
        if (norm := normalize_margin_type(margin_type)) is None:
            raise reqs.AsterError(-1102, f"Invalid marginType: {margin_type!r}")
        ps = self._positions.get(account_id, {}).values()
        if any(p.symbol == symbol and p.qty for p in ps):
            raise reqs.AsterError(-4048, "Margin type cannot be changed if there exists position.")
        self.metrics["set_margin_type"] += 1
        self._margin_types.setdefault(account_id, {})[symbol] = norm

    async def modify_position_margin(
        self,
        account_id: str,
        symbol: str,
        amount: Decimal,
        *,
        add: bool,
        position_side: PosSide | str | None = None,
    ) -> dict:
        self._ensure(account_id)
        sym = str(symbol or "").strip().upper()
        if not sym:
            raise reqs.AsterError(-1102, "symbol is required")
        amt = amount if isinstance(amount, Decimal) else Decimal(str(amount))
        if not amt.is_finite() or amt <= 0:
            raise reqs.AsterError(-1102, "amount must be positive")
        ps = (
            PosSide.BOTH
            if position_side is None
            else position_side
            if isinstance(position_side, PosSide)
            else PosSide(str(position_side).strip().upper() or "BOTH")
        )
        if self._margin_types.get(account_id, {}).get(sym, "CROSSED") != "ISOLATED":
            raise reqs.AsterError(-4048, "Position margin type is not ISOLATED.")
        pos = self._positions.get(account_id, {}).get((sym, ps))
        if pos is None or pos.qty == 0:
            raise reqs.AsterError(-4050, "No open position for margin adjustment.")
        avail = max(_ZERO, self.balances[account_id] - self._extra_isolated_margin(account_id))
        if add:
            if amt > avail:
                raise reqs.AsterError(-4050, "Cross balance insufficient.")
            pos.extra_isolated_margin += amt
        else:
            if amt > pos.extra_isolated_margin:
                raise reqs.AsterError(-4051, "Isolated balance insufficient.")
            pos.extra_isolated_margin -= amt
        self.metrics["modify_position_margin"] += 1
        return {
            "amount": format(amt, "f"),
            "code": 200,
            "msg": "Successfully modify position margin.",
            "type": 1 if add else 2,
        }

    async def get_position_mode(self, account_id: str) -> bool:
        self._ensure(account_id, "get_position_mode")
        return self.hedge

    async def set_position_mode(self, account_id: str, dual: bool) -> None:
        self._ensure(account_id)
        if any(p.qty for p in self._positions.get(account_id, {}).values()):
            raise reqs.AsterError(-4067, "Position mode cannot be changed while positions are open")
        self.metrics["set_position_mode"] += 1
        self.hedge = dual

    def audit(self, account_id: str) -> dict[str, object]:
        self._ensure(account_id)
        ps = self._positions.get(account_id, {}).values()
        oo = self._open_orders.get(account_id, {}).values()
        pos = [
            {"symbol": p.symbol, "position_side": p.position_side.value, "qty": str(p.qty)}
            for p in ps
            if p.qty
        ]
        open_ids = sorted(o.client_order_id for o in oo if o.status == "NEW")
        return {"positions": pos, "open_orders": open_ids}

    def _mark_terminal(self, account_id: str, order: OrderDTO, status: str) -> None:
        order.status = status
        self._open_orders.get(account_id, {}).pop(order.client_order_id, None)

    def _ensure(self, account_id: str, metric: str | None = None) -> None:
        if account_id not in self.balances:
            self.add_account(account_id)
        if metric is not None:
            self.metrics[metric] += 1

    def _fill_market(self, account_id: str, order: OrderDTO, price: Decimal) -> None:
        acct_pos = self._positions.setdefault(account_id, {})
        key = (order.symbol, order.position_side)
        if (pos := acct_pos.get(key)) is None:
            lev = self._leverage.get((account_id, order.symbol), 20)
            pos = acct_pos[key] = _ShadowPosition(order.symbol, order.position_side, leverage=lev)
        old_qty, fill_qty = pos.qty, (abs(pos.qty) if order.close_position else order.orig_qty)
        delta = fill_qty if order.side == Side.BUY else -fill_qty
        closes = old_qty != 0 and old_qty * delta < 0
        if order.type in CONDITIONAL_TYPES and not closes:
            return self._mark_terminal(account_id, order, "EXPIRED")
        is_hedge, over = order.position_side != PosSide.BOTH, closes and abs(delta) > abs(old_qty)
        if over and (is_hedge or order.reduce_only or order.close_position):
            if is_hedge and not order.close_position:
                return self._mark_terminal(account_id, order, "EXPIRED")
            delta, fill_qty = -old_qty, abs(old_qty)
        new_qty = old_qty + delta
        if (old_qty != 0 and new_qty * old_qty < 0) or (old_qty == 0 and new_qty != 0):
            pos.entry_price = price
            pos.extra_isolated_margin = _ZERO
        elif abs(new_qty) > abs(old_qty) and (total := abs(old_qty) + abs(delta)) > 0:
            pos.entry_price = (abs(old_qty) * pos.entry_price + abs(delta) * price) / total
        pos.qty, order.executed_qty, order.avg_price = new_qty, fill_qty, price
        if new_qty == 0:
            pos.extra_isolated_margin = _ZERO
        self._mark_terminal(account_id, order, "FILLED")
        self._update_seq += 1
        order.update_time = self._update_seq
        if new_qty == 0:
            for c in list(self._open_orders.get(account_id, {}).values()):
                same = c.symbol == order.symbol and c.position_side == order.position_side
                if same and c.status == "NEW" and c.type in CONDITIONAL_TYPES:
                    self._mark_terminal(account_id, c, "EXPIRED")
                    c.update_time = self._update_seq

    def _trigger_conditionals(self) -> None:
        items = [(a, o) for a, acct in self._open_orders.items() for o in list(acct.values())]
        px = self.market_price
        for aid, order in items:
            if order.status != "NEW" or order.type not in CONDITIONAL_TYPES:
                continue
            pos = self._positions.get(aid, {}).get((order.symbol, order.position_side))
            if pos is None or pos.qty == 0:
                self._mark_terminal(aid, order, "EXPIRED")
                continue
            is_long, is_stop = pos.qty > 0, order.type in {"STOP_MARKET", "STOP"}
            closes = order.side == (Side.SELL if is_long else Side.BUY)
            hit = px <= order.stop_price if is_long == is_stop else px >= order.stop_price
            if closes and hit:
                self._fill_market(aid, order, px)
