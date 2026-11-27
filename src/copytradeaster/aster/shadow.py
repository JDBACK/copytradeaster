"""Local exchange adapter for explicitly marked SHADOW follower accounts.

This adapter is intentionally separate from :class:`AsterClient`: it has no
credentials, no HTTP transport, and no signing path.  It implements the small
exchange surface consumed by the coordinator/executor so a load run can use
the real SQLite journal and trading pipeline for many logical followers while
only the configured REAL accounts touch testnet.

The adapter is not a production execution mode.  App enables it only when
``CT_SHADOW_ACCOUNTS_ENABLED=true`` and the configured REST endpoint is the
testnet endpoint.
"""

from __future__ import annotations

import time
from collections import Counter
from dataclasses import dataclass
from decimal import Decimal

from copytradeaster.aster.models import BalanceDTO, ExchangeInfo, OrderDTO, PositionDTO
from copytradeaster.aster.trading_api import AsterError, PlaceOrderRequest
from copytradeaster.domain.models import PosSide, Side, normalize_margin_type

CONDITIONAL_TYPES = {"STOP_MARKET", "STOP", "TAKE_PROFIT_MARKET", "TAKE_PROFIT"}


@dataclass(slots=True)
class _ShadowOrder:
    account_id: str
    symbol: str
    side: Side
    type: str
    orig_qty: Decimal
    price: Decimal
    stop_price: Decimal
    reduce_only: bool
    close_position: bool
    position_side: PosSide
    working_type: str
    client_order_id: str
    order_id: int
    status: str = "NEW"
    executed_qty: Decimal = Decimal(0)
    avg_price: Decimal = Decimal(0)
    update_time: int = 0

    def dto(self) -> OrderDTO:
        return OrderDTO(
            orderId=self.order_id,
            clientOrderId=self.client_order_id,
            symbol=self.symbol,
            side=self.side,
            type=self.type,
            status=self.status,
            origQty=self.orig_qty,
            executedQty=self.executed_qty,
            avgPrice=self.avg_price,
            price=self.price,
            stopPrice=self.stop_price,
            reduceOnly=self.reduce_only,
            closePosition=self.close_position,
            positionSide=self.position_side,
            workingType=self.working_type,
            timeInForce="GTC",
            updateTime=self.update_time,
        )


@dataclass(slots=True)
class _ShadowPosition:
    account_id: str
    symbol: str
    position_side: PosSide
    qty: Decimal = Decimal(0)
    entry_price: Decimal = Decimal(0)
    leverage: int = 20
    extra_isolated_margin: Decimal = Decimal(0)


class ShadowExchange:
    """Exchange-like state machine for SHADOW accounts.

    All state is namespaced by account id.  The public methods mirror the
    methods used by ``AsterClient``; they deliberately do not expose signing
    or credentials.  ``metrics`` is used by load reports and safety tests.
    """

    def __init__(
        self,
        *,
        hedge: bool,
        initial_balance: Decimal = Decimal("1000"),
        fill_price: Decimal = Decimal("65000"),
        auto_trigger_conditionals: bool = True,
    ) -> None:
        self.hedge = hedge
        self.initial_balance = initial_balance
        self.market_price = fill_price
        self.auto_trigger_conditionals = auto_trigger_conditionals
        self.balances: dict[str, Decimal] = {}
        self._positions: dict[tuple[str, str, PosSide], _ShadowPosition] = {}
        self._positions_by_account: dict[str, dict[tuple[str, PosSide], _ShadowPosition]] = {}
        self._orders: dict[tuple[str, str], _ShadowOrder] = {}
        self._open_orders_by_account: dict[str, dict[str, _ShadowOrder]] = {}
        self._order_seq = 0
        self._update_seq = 0
        self._leverage: dict[tuple[str, str], int] = {}
        self._margin_types: dict[tuple[str, str], str] = {}
        self._margin_types_by_account: dict[str, dict[str, str]] = {}
        self.metrics: Counter[str] = Counter()
        self.signed_requests = 0
        self.partial_market_fill_ratio: Decimal | None = None

    def add_account(self, account_id: str, balance: Decimal | None = None) -> None:
        self.balances.setdefault(account_id, balance or self.initial_balance)

    def set_market_price(self, price: Decimal) -> None:
        if price <= 0:
            return
        self.market_price = price
        if self.auto_trigger_conditionals:
            self._trigger_conditionals()

    async def server_time(self) -> int:
        self.metrics["server_time"] += 1
        return int(time.time() * 1000)

    async def exchange_info(self, force: bool = False) -> ExchangeInfo:
        del force
        self.metrics["exchange_info"] += 1
        return ExchangeInfo.model_validate(
            {
                "symbols": [
                    {
                        "symbol": "BTCUSDT",
                        "status": "TRADING",
                        "contractType": "PERPETUAL",
                        "triggerProtect": False,
                        "filters": [
                            {"filterType": "PRICE_FILTER", "tickSize": "0.1"},
                            {
                                "filterType": "LOT_SIZE",
                                "minQty": "0.001",
                                "maxQty": "1000",
                                "stepSize": "0.001",
                            },
                            {
                                "filterType": "MARKET_LOT_SIZE",
                                "minQty": "0.001",
                                "maxQty": "120",
                                "stepSize": "0.001",
                            },
                            {"filterType": "MIN_NOTIONAL", "notional": "5"},
                        ],
                        "orderTypes": ["MARKET", "STOP_MARKET", "TAKE_PROFIT_MARKET"],
                    }
                ],
                "rateLimits": [],
            }
        )

    async def balance(self, account_id: str) -> list[BalanceDTO]:
        self._ensure_account(account_id)
        self.metrics["balance"] += 1
        balance = self.balances[account_id]
        extra_margin = sum(
            (
                p.extra_isolated_margin
                for p in self._positions_by_account.get(account_id, {}).values()
                if p.qty != 0 and p.extra_isolated_margin > 0
            ),
            Decimal(0),
        )
        available = max(Decimal(0), balance - extra_margin)
        return [
            BalanceDTO(
                asset="USDT",
                balance=balance,
                crossWalletBalance=balance,
                crossUnPnl=Decimal(0),
                availableBalance=available,
                maxWithdrawAmount=available,
            )
        ]

    async def position_risk(self, account_id: str, symbol: str | None = None) -> list[PositionDTO]:
        self._ensure_account(account_id)
        self.metrics["position_risk"] += 1
        out: list[PositionDTO] = []
        present_symbols: set[str] = set()
        acct_margins = self._margin_types_by_account.get(account_id, {})
        for position in self._positions_by_account.get(account_id, {}).values():
            if position.qty == 0:
                continue
            if symbol is not None and position.symbol != symbol:
                continue
            present_symbols.add(position.symbol)
            mode = acct_margins.get(position.symbol, "CROSSED")
            wire_mode = "isolated" if mode == "ISOLATED" else "cross"
            isolated_wallet = (
                abs(position.qty) * position.entry_price / Decimal(max(1, position.leverage))
                + position.extra_isolated_margin
                if mode == "ISOLATED"
                else Decimal(0)
            )
            out.append(
                PositionDTO(
                    symbol=position.symbol,
                    positionAmt=position.qty,
                    entryPrice=position.entry_price,
                    markPrice=self.market_price,
                    leverage=position.leverage,
                    liquidationPrice=Decimal(0),
                    marginType=wire_mode,
                    isolatedMargin=isolated_wallet,
                    isolatedWallet=isolated_wallet,
                    positionSide=position.position_side,
                    unRealizedProfit=Decimal(0),
                )
            )
        # Emit flat positionRisk rows for symbols whose margin mode was explicitly configured
        # (matching real Aster V3 flat rows needed by SET_MARGIN_TYPE verification).
        flat_sides = (PosSide.LONG, PosSide.SHORT) if self.hedge else (PosSide.BOTH,)
        for sym, mode in acct_margins.items():
            if sym in present_symbols:
                continue
            if symbol is not None and sym != symbol:
                continue
            wire_mode = "isolated" if mode == "ISOLATED" else "cross"
            lev = self._leverage.get((account_id, sym), 20)
            for ps in flat_sides:
                out.append(
                    PositionDTO(
                        symbol=sym,
                        positionAmt=Decimal(0),
                        entryPrice=Decimal(0),
                        markPrice=self.market_price,
                        leverage=lev,
                        liquidationPrice=Decimal(0),
                        marginType=wire_mode,
                        isolatedMargin=Decimal(0),
                        isolatedWallet=Decimal(0),
                        positionSide=ps,
                        unRealizedProfit=Decimal(0),
                    )
                )
        return sorted(out, key=lambda p: (p.symbol, p.position_side.value))

    async def open_orders(self, account_id: str, symbol: str | None = None) -> list[OrderDTO]:
        self._ensure_account(account_id)
        self.metrics["open_orders"] += 1
        orders = [
            order
            for order in self._open_orders_by_account.get(account_id, {}).values()
            if order.status == "NEW" and (symbol is None or order.symbol == symbol)
        ]
        return [o.dto() for o in sorted(orders, key=lambda o: o.update_time)]

    async def query_order(
        self,
        account_id: str,
        symbol: str,
        *,
        orig_client_order_id: str | None = None,
        order_id: int | None = None,
    ) -> OrderDTO | None:
        self._ensure_account(account_id)
        self.metrics["query_order"] += 1
        order = None
        if orig_client_order_id is not None:
            order = self._orders.get((account_id, orig_client_order_id))
        elif order_id is not None:
            order = next(
                (
                    candidate
                    for candidate in self._orders.values()
                    if candidate.account_id == account_id and candidate.order_id == order_id
                ),
                None,
            )
        if order is None or order.symbol != symbol:
            return None
        return order.dto()

    async def all_orders(
        self, account_id: str, symbol: str, *, limit: int = 1000
    ) -> list[OrderDTO]:
        self._ensure_account(account_id)
        self.metrics["all_orders"] += 1
        orders = [
            order
            for order in self._orders.values()
            if order.account_id == account_id and order.symbol == symbol
        ]
        return [
            order.dto()
            for order in sorted(orders, key=lambda item: item.update_time, reverse=True)[:limit]
        ]

    async def query_order_history(
        self,
        account_id: str,
        symbol: str,
        *,
        orig_client_order_id: str,
    ) -> OrderDTO | None:
        self._ensure_account(account_id)
        self.metrics["query_order_history"] += 1
        order = self._orders.get((account_id, orig_client_order_id))
        if order is None or order.symbol != symbol:
            return None
        return order.dto()

    async def place_order(self, account_id: str, req: PlaceOrderRequest) -> OrderDTO:
        self._ensure_account(account_id)
        self.metrics["place_order"] += 1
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
        self._order_seq += 1
        self._update_seq += 1
        quantity = req.quantity or Decimal(0)
        order = _ShadowOrder(
            account_id=account_id,
            symbol=req.symbol,
            side=req.side,
            type=req.type,
            orig_qty=quantity,
            price=req.price or Decimal(0),
            stop_price=req.stop_price or Decimal(0),
            reduce_only=req.reduce_only or req.close_position or req.type in CONDITIONAL_TYPES,
            close_position=req.close_position,
            position_side=req.position_side,
            working_type=req.working_type or "MARK_PRICE",
            client_order_id=req.new_client_order_id,
            order_id=self._order_seq,
            update_time=self._update_seq,
        )
        if req.type == "MARKET":
            key = (account_id, req.symbol, req.position_side)
            old = self._positions.get(
                key, _ShadowPosition(account_id, req.symbol, req.position_side)
            ).qty
            signed = quantity if req.side == Side.BUY else -quantity
            opens_hedge = (
                req.position_side == PosSide.LONG
                and req.side == Side.BUY
                or req.position_side == PosSide.SHORT
                and req.side == Side.SELL
            )
            if req.position_side != PosSide.BOTH:
                if not opens_hedge and (old == 0 or old * signed >= 0 or abs(signed) > abs(old)):
                    raise AsterError(-2022, "ReduceOnly Order is rejected.")
            elif (
                req.reduce_only
                and (old == 0 or old * signed >= 0 or abs(signed) > abs(old))
                and not opens_hedge
            ):
                raise AsterError(-2022, "ReduceOnly Order is rejected.")
            if self.partial_market_fill_ratio is not None:
                ratio = min(max(self.partial_market_fill_ratio, Decimal(0)), Decimal(1))
                order.orig_qty *= ratio
            self._fill_market(order, self.market_price)
        self._orders[(account_id, order.client_order_id)] = order
        if order.status == "NEW":
            self._open_orders_by_account.setdefault(account_id, {})[order.client_order_id] = order
        return order.dto()

    async def cancel_order(
        self,
        account_id: str,
        symbol: str,
        *,
        orig_client_order_id: str | None = None,
        order_id: int | None = None,
    ) -> OrderDTO:
        self._ensure_account(account_id)
        self.metrics["cancel_order"] += 1
        order = None
        if orig_client_order_id is not None:
            order = self._orders.get((account_id, orig_client_order_id))
        elif order_id is not None:
            order = next(
                (
                    candidate
                    for candidate in self._open_orders_by_account.get(account_id, {}).values()
                    if candidate.order_id == order_id
                ),
                None,
            )
        if order is None or order.symbol != symbol or order.status != "NEW":
            raise AsterError(-2011, "Unknown order sent.")
        self._update_seq += 1
        self._mark_order_terminal(order, "CANCELED")
        order.update_time = self._update_seq
        return order.dto()

    async def set_leverage(self, account_id: str, symbol: str, leverage: int) -> None:
        self._ensure_account(account_id)
        self.metrics["set_leverage"] += 1
        self._leverage[(account_id, symbol)] = leverage
        for position in self._positions_by_account.get(account_id, {}).values():
            if position.symbol == symbol:
                position.leverage = leverage

    async def set_margin_type(self, account_id: str, symbol: str, margin_type: str) -> None:
        self._ensure_account(account_id)
        normalized = normalize_margin_type(margin_type)
        if normalized is None:
            raise AsterError(-1102, f"Invalid marginType: {margin_type!r}")
        if any(
            p.symbol == symbol and p.qty != 0
            for p in self._positions_by_account.get(account_id, {}).values()
        ):
            raise AsterError(-4048, "Margin type cannot be changed if there exists position.")
        self.metrics["set_margin_type"] += 1
        self._margin_types[(account_id, symbol)] = normalized
        self._margin_types_by_account.setdefault(account_id, {})[symbol] = normalized

    async def modify_position_margin(
        self,
        account_id: str,
        symbol: str,
        amount: Decimal,
        *,
        add: bool,
        position_side: PosSide | str | None = None,
    ) -> dict:
        self._ensure_account(account_id)
        normalized_symbol = str(symbol or "").strip().upper()
        if not normalized_symbol:
            raise AsterError(-1102, "symbol is required")
        amt = amount if isinstance(amount, Decimal) else Decimal(str(amount))
        if not amt.is_finite() or amt <= 0:
            raise AsterError(-1102, "amount must be positive")
        if position_side is None:
            ps = PosSide.BOTH
        elif isinstance(position_side, PosSide):
            ps = position_side
        else:
            ps = PosSide(str(position_side).strip().upper() or "BOTH")
        mode = self._margin_types_by_account.get(account_id, {}).get(normalized_symbol, "CROSSED")
        if mode != "ISOLATED":
            raise AsterError(-4048, "Position margin type is not ISOLATED.")
        position = self._positions.get((account_id, normalized_symbol, ps))
        if position is None or position.qty == 0:
            raise AsterError(-4050, "No open position for margin adjustment.")
        extra_used = sum(
            (
                p.extra_isolated_margin
                for p in self._positions_by_account.get(account_id, {}).values()
                if p.qty != 0 and p.extra_isolated_margin > 0
            ),
            Decimal(0),
        )
        available = max(Decimal(0), self.balances[account_id] - extra_used)
        if add:
            if amt > available:
                raise AsterError(-4050, "Cross balance insufficient.")
            position.extra_isolated_margin += amt
        else:
            if amt > position.extra_isolated_margin:
                raise AsterError(-4051, "Isolated balance insufficient.")
            position.extra_isolated_margin -= amt
        self.metrics["modify_position_margin"] += 1
        return {
            "amount": format(amt, "f"),
            "code": 200,
            "msg": "Successfully modify position margin.",
            "type": 1 if add else 2,
        }

    async def get_position_mode(self, account_id: str) -> bool:
        self._ensure_account(account_id)
        self.metrics["get_position_mode"] += 1
        return self.hedge

    async def set_position_mode(self, account_id: str, dual: bool) -> None:
        self._ensure_account(account_id)
        if any(p.qty != 0 for p in self._positions_by_account.get(account_id, {}).values()):
            raise AsterError(-4067, "Position mode cannot be changed while positions are open")
        self.metrics["set_position_mode"] += 1
        self.hedge = dual

    def audit(self, account_id: str) -> dict[str, object]:
        """Return non-secret state for load assertions and reports."""
        self._ensure_account(account_id)
        positions = [
            {
                "symbol": p.symbol,
                "position_side": p.position_side.value,
                "qty": str(p.qty),
            }
            for p in self._positions_by_account.get(account_id, {}).values()
            if p.qty != 0
        ]
        orders = [
            o.client_order_id
            for o in self._open_orders_by_account.get(account_id, {}).values()
            if o.status == "NEW"
        ]
        return {"positions": positions, "open_orders": sorted(orders)}

    def _mark_order_terminal(self, order: _ShadowOrder, status: str) -> None:
        order.status = status
        acct_open = self._open_orders_by_account.get(order.account_id)
        if acct_open is not None:
            acct_open.pop(order.client_order_id, None)

    def _ensure_account(self, account_id: str) -> None:
        if account_id not in self.balances:
            self.add_account(account_id)

    def _fill_market(self, order: _ShadowOrder, price: Decimal) -> None:
        key = (order.account_id, order.symbol, order.position_side)
        position = self._positions.get(key)
        if position is None:
            position = _ShadowPosition(
                account_id=order.account_id,
                symbol=order.symbol,
                position_side=order.position_side,
                leverage=self._leverage.get((order.account_id, order.symbol), 20),
            )
            self._positions[key] = position
            self._positions_by_account.setdefault(order.account_id, {})[
                (order.symbol, order.position_side)
            ] = position
        old_qty = position.qty
        fill_qty = abs(old_qty) if order.close_position else order.orig_qty
        signed_delta = fill_qty if order.side == Side.BUY else -fill_qty
        closes = old_qty != 0 and old_qty * signed_delta < 0
        if order.type in CONDITIONAL_TYPES and not closes:
            self._mark_order_terminal(order, "EXPIRED")
            return
        if (
            closes
            and abs(signed_delta) > abs(old_qty)
            and (order.position_side != PosSide.BOTH or order.reduce_only or order.close_position)
        ):
            if order.position_side != PosSide.BOTH and not order.close_position:
                self._mark_order_terminal(order, "EXPIRED")
                return
            signed_delta = -old_qty
            fill_qty = abs(old_qty)
        new_qty = old_qty + signed_delta
        if (old_qty != 0 and new_qty * old_qty < 0) or (old_qty == 0 and new_qty != 0):
            position.entry_price = price
            position.extra_isolated_margin = Decimal(0)
        elif abs(new_qty) > abs(old_qty):
            total = abs(old_qty) + abs(signed_delta)
            if total > 0:
                position.entry_price = (
                    abs(old_qty) * position.entry_price + abs(signed_delta) * price
                ) / total
        position.qty = new_qty
        if new_qty == 0:
            position.extra_isolated_margin = Decimal(0)
        self._mark_order_terminal(order, "FILLED")
        order.executed_qty = fill_qty
        order.avg_price = price
        self._update_seq += 1
        order.update_time = self._update_seq
        if new_qty == 0:
            for candidate in list(self._open_orders_by_account.get(order.account_id, {}).values()):
                if (
                    candidate.symbol == order.symbol
                    and candidate.position_side == order.position_side
                    and candidate.status == "NEW"
                    and candidate.type in CONDITIONAL_TYPES
                ):
                    self._mark_order_terminal(candidate, "EXPIRED")
                    candidate.update_time = self._update_seq

    def _trigger_conditionals(self) -> None:
        open_orders = [
            order
            for acct_orders in self._open_orders_by_account.values()
            for order in list(acct_orders.values())
        ]
        for order in open_orders:
            if order.status != "NEW" or order.type not in CONDITIONAL_TYPES:
                continue
            position = self._positions.get((order.account_id, order.symbol, order.position_side))
            if position is None or position.qty == 0:
                self._mark_order_terminal(order, "EXPIRED")
                continue
            is_long = position.qty > 0
            is_stop = order.type in {"STOP_MARKET", "STOP"}
            triggered = (
                is_long and order.side == Side.SELL and self.market_price <= order.stop_price
            ) or (not is_long and order.side == Side.BUY and self.market_price >= order.stop_price)
            if not is_stop:
                triggered = (
                    is_long and order.side == Side.SELL and self.market_price >= order.stop_price
                ) or (
                    not is_long and order.side == Side.BUY and self.market_price <= order.stop_price
                )
            if triggered:
                self._fill_market(order, self.market_price)


__all__ = ["ShadowExchange"]
