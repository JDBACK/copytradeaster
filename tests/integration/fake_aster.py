"""In-memory Aster V3 surface for end-to-end tests. No HTTP.

Supports: balances, positions (one-way and hedge), MARKET fills at a
configurable price, STOP_MARKET triggering on price movement, open-order
tracking, current/history order queries, cancel_order, leverage/mode endpoints and injected
failures (HTTP 503, timeout, -2019 margin).
"""

from __future__ import annotations

import asyncio
import time
from dataclasses import dataclass
from decimal import Decimal

from copytradeaster.aster.trading_api import AsterError
from copytradeaster.domain.models import PosSide, Side, SymbolFilters

D = Decimal
CONDITIONAL_TYPES = {"STOP_MARKET", "STOP", "TAKE_PROFIT_MARKET", "TAKE_PROFIT"}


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
        self.update_seq = seq
        self.update_time = seq

    def model_dump(self):
        return {"clientOrderId": self.client_order_id}


def btc_filters(step="0.001", tick="0.1", min_qty="0.001") -> SymbolFilters:
    return SymbolFilters(
        symbol="BTCUSDT",
        tick_size=D(tick),
        step_size=D(step),
        min_qty=D(min_qty),
        max_qty=D(1000),
        market_max_qty=D(120),
        min_notional=D(5),
    )


class FakeAster:
    def __init__(self, fill_price: Decimal | None = None) -> None:
        fill_price = fill_price if fill_price is not None else D("65000")
        self.fill_price = fill_price
        self.price = fill_price
        self.balances: dict[str, Decimal] = {}
        self.positions: dict[tuple[str, str], Decimal] = {}  # (account, pos_side)->signed qty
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
        self.orders: dict[str, FakeOrder] = {}  # key: account|coid
        self.open_order_coids: dict[str, set[str]] = {}
        self._seq = 0
        self._lock = asyncio.Lock()
        self.fail_next: dict[str, str | None] = {}
        # Values: 503/timeout/-2019 fail before acceptance; 503-after-fill
        # applies and journals a MARKET fill, then loses the response.
        self.fail_order_types: dict[tuple[str, str], int] = {}
        self.placed_log: list[tuple[str, str]] = []
        self.canceled_log: list[tuple[str, str]] = []
        self.margin_adjust_log: list[tuple[str, str, Decimal, bool, str | None]] = []
        self.partial_market_fill_ratio: Decimal | None = None

    # --- helpers ---------------------------------------------------------------

    def add_account(self, account_id: str, usdt: Decimal) -> None:
        self.balances[account_id] = usdt
        self.leverages.setdefault(account_id, 20)

    @staticmethod
    def _k(account_id: str, coid: str) -> str:
        return f"{account_id}|{coid}"

    def set_price(self, price: Decimal) -> list[FakeOrder]:
        """Moves the market; returns protective orders triggered by the move."""
        self.price = price
        triggered: list[FakeOrder] = []
        for key, order in self.orders.items():
            if order.status != "NEW" or order.type not in CONDITIONAL_TYPES:
                continue
            account = key.split("|", 1)[0]
            qty = self.positions.get((account, f"{order.symbol}:{order.position_side.value}"), D(0))
            if qty == 0:
                order.status = "EXPIRED"
                self.open_order_coids.get(account, set()).discard(order.client_order_id)
                continue
            long_pos = qty > 0
            is_stop = order.type in {"STOP_MARKET", "STOP"}
            trigger = (
                (long_pos and order.side == Side.SELL and price <= order.stop_price)
                or (not long_pos and order.side == Side.BUY and price >= order.stop_price)
                if is_stop
                else (
                    (long_pos and order.side == Side.SELL and price >= order.stop_price)
                    or (not long_pos and order.side == Side.BUY and price <= order.stop_price)
                )
            )
            if trigger:
                self._fill_order(key, order, price)
                triggered.append(order)
        return triggered

    def _position_sign(self, account_id: str, symbol: str) -> int:
        qty = self.positions.get((account_id, f"{symbol}:BOTH"), D(0))
        return 1 if qty > 0 else (-1 if qty < 0 else 0)

    def _fill_order(self, key: str, order: FakeOrder, price: Decimal) -> None:
        """Exchange-like fill accounting: increases average-in at the last fill
        price, reductions keep the entry, flips re-base it. The previous fake
        averaged reductions too - mirroring (and thus hiding) the projector bug."""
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
                # Fixed oversized HEDGE conditionals are exchange-invalid at
                # trigger time; they do not silently flip the leg.
                order.status = "EXPIRED"
                return
            signed_delta = -old
            fill_qty = abs(old)
        order.status = "FILLED"
        order.executed_qty = fill_qty
        order.avg_price = price
        new_qty = old + signed_delta
        if new_qty == 0:
            self.positions.pop(pk, None)
            self.entry_prices.pop(pk, None)
            self.extra_isolated_margins.pop(pk, None)
            self.unrealized_profits.pop(pk, None)
            self._expire_conditionals(account, order.symbol, order.position_side, except_=order)
            return
        if old != 0 and new_qty * old < 0:
            self.entry_prices[pk] = price  # flip: remainder opened by this fill
            self.extra_isolated_margins.pop(pk, None)
            self.unrealized_profits.pop(pk, None)
        elif abs(new_qty) > abs(old):
            ep_old = self.entry_prices.get(pk, price)
            total = abs(old) + abs(signed_delta)
            self.entry_prices[pk] = (abs(old) * ep_old + abs(signed_delta) * price) / total
        # reduction: entry price stays
        self.positions[pk] = new_qty

    def _expire_conditionals(
        self, account_id: str, symbol: str, pos_side: PosSide, *, except_: FakeOrder
    ) -> None:
        for key, candidate in self.orders.items():
            if (
                candidate is not except_
                and key.startswith(f"{account_id}|")
                and candidate.symbol == symbol
                and candidate.position_side == pos_side
                and candidate.status == "NEW"
                and candidate.type in CONDITIONAL_TYPES
            ):
                candidate.status = "EXPIRED"

    def next_coid(self) -> str:
        self._seq += 1
        return f"fake-{self._seq}"

    def trigger_stop_fill(self, account_id: str) -> None:
        """Force-fill this account's resting STOP_MARKET (manual stop touch)."""
        for key, order in list(self.orders.items()):
            if (
                key.startswith(f"{account_id}|")
                and order.status == "NEW"
                and order.type in {"STOP_MARKET", "STOP"}
            ):
                self._fill_order(key, order, order.stop_price)

    def _consume_failure(self, account_id: str) -> str | None:
        failure = self.fail_next.get(account_id)
        if failure is not None:
            self.fail_next[account_id] = None
        return failure

    # --- AsterClient-compatible surface -----------------------------------------

    async def server_time(self) -> int:
        return int(time.time() * 1000)

    async def exchange_info(self, force: bool = False):
        del force
        from copytradeaster.aster.models import ExchangeInfo

        symbols_payload = [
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
        ]
        for sym, flt in self.extra_symbols.items():
            if sym == "BTCUSDT":
                continue
            symbols_payload.append(
                {
                    "symbol": sym,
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

    async def balance(self, account_id: str):
        from copytradeaster.aster.models import BalanceDTO

        bal = self.balances.get(account_id, D(1000))
        available = max(D(0), bal - self._used_margin(account_id))
        return [
            BalanceDTO(
                asset="USDT",
                balance=bal,
                crossWalletBalance=bal,
                crossUnPnl=D(0),
                availableBalance=available,
                maxWithdrawAmount=available,
            )
        ]

    async def position_risk(self, account_id: str, symbol: str | None = None):
        from copytradeaster.aster.models import PositionDTO

        out = []
        present_symbols: set[str] = set()
        for (account, side_key), qty in self.positions.items():
            if account != account_id or qty == 0:
                continue
            sym = side_key.rsplit(":", 1)[0]
            ps = PosSide(side_key.rsplit(":", 1)[1])
            if symbol is not None and sym != symbol:
                continue
            present_symbols.add(sym)
            sym_price = self.symbol_prices.get(sym, self.price)
            entry = self.entry_prices.get((account, side_key), sym_price)
            leverage = (
                self.symbol_leverages.get((account, sym), self.leverages.get(account, 20)) or 20
            )
            margin_type = self.margin_types.get((account_id, sym), "cross")
            # Realistic cross liquidation: entry*(1 -/+ 1/leverage) by side.
            # A hardcoded placeholder (e.g. 100) trips the PM-B7
            # liquidation-vs-stop safety net on every leg; the fake must not
            # lie about geometry the engine is required to respect.
            side_sign = D(1) if qty > 0 else D(-1)
            extra_iso = self.extra_isolated_margins.get((account, side_key), D(0))
            un_pnl = self.unrealized_profits.get((account, side_key), D(0))
            iso_wallet = (
                abs(qty) * entry / D(leverage) + extra_iso
                if margin_type.upper() == "ISOLATED"
                else D(0)
            )
            iso_margin = iso_wallet + un_pnl if margin_type.upper() == "ISOLATED" else D(0)
            if margin_type.upper() == "ISOLATED" and iso_wallet > 0:
                liq = (entry - side_sign * (iso_wallet / abs(qty))).quantize(D("0.1"))
            else:
                liq = (entry * (D(1) - side_sign / D(leverage))).quantize(D("0.1"))
            out.append(
                PositionDTO(
                    symbol=sym,
                    positionAmt=qty,
                    entryPrice=entry,
                    markPrice=sym_price,
                    leverage=leverage,
                    liquidationPrice=liq if liq > 0 else D(0),
                    marginType=margin_type,
                    isolatedMargin=iso_margin,
                    isolatedWallet=iso_wallet,
                    positionSide=ps,
                    unRealizedProfit=un_pnl,
                )
            )
        flat_candidates = {"BTCUSDT"}
        for acct, sym in self.margin_types:
            if acct == account_id:
                flat_candidates.add(sym)
        for acct, sym in self.symbol_leverages:
            if acct == account_id:
                flat_candidates.add(sym)
        for flat_sym in sorted(flat_candidates):
            if symbol is not None and flat_sym != symbol:
                continue
            if flat_sym in present_symbols:
                continue
            out.append(
                PositionDTO(
                    symbol=flat_sym,
                    positionAmt=D(0),
                    entryPrice=D(0),
                    markPrice=self.symbol_prices.get(flat_sym, self.price),
                    leverage=self.symbol_leverages.get(
                        (account_id, flat_sym), self.leverages.get(account_id, 20)
                    ),
                    liquidationPrice=D(0),
                    marginType=self.margin_types.get((account_id, flat_sym), "cross"),
                    isolatedMargin=D(0),
                    isolatedWallet=D(0),
                    positionSide=PosSide.BOTH,
                    unRealizedProfit=D(0),
                )
            )
        return out

    async def open_orders(self, account_id: str, symbol: str | None = None):
        out = []
        for key, order in self.orders.items():
            if not key.startswith(f"{account_id}|"):
                continue
            if order.status != "NEW":
                continue
            if symbol is not None and order.symbol != symbol:
                continue
            out.append(order)
        return sorted(out, key=lambda o: o.update_seq)

    async def query_order(
        self,
        account_id: str,
        symbol: str,
        *,
        orig_client_order_id: str | None = None,
        order_id: int | None = None,
    ):
        del symbol
        if orig_client_order_id is None:
            return None
        return self.orders.get(self._k(account_id, orig_client_order_id))

    async def all_orders(self, account_id: str, symbol: str, *, limit: int = 1000):
        orders = [
            order
            for key, order in self.orders.items()
            if key.startswith(f"{account_id}|") and order.symbol == symbol
        ]
        return sorted(orders, key=lambda order: order.update_seq, reverse=True)[:limit]

    async def query_order_history(self, account_id: str, symbol: str, *, orig_client_order_id: str):
        order = self.orders.get(self._k(account_id, orig_client_order_id))
        if order is None or order.symbol != symbol:
            return None
        return order

    async def place_order(self, account_id: str, req):
        failure_key = (account_id, req.type)
        remaining = self.fail_order_types.get(failure_key, 0)
        if remaining > 0:
            self.fail_order_types[failure_key] = remaining - 1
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
            symbol=req.symbol,
            side=req.side,
            type=req.type,
            orig_qty=req.quantity or D(0),
            price=req.price or D(0),
            stop_price=req.stop_price or D(0),
            # Live Aster reports reduceOnly=true for accepted closePosition
            # conditionals even though the request correctly omits the field.
            reduce_only=req.reduce_only or req.close_position or req.type in CONDITIONAL_TYPES,
            close_position=req.close_position,
            position_side=req.position_side,
            working_type=req.working_type or "MARK_PRICE",
            client_order_id=req.new_client_order_id,
            order_id=self._seq,
            update_seq=self._seq,
        )
        if req.type == "MARKET":
            pk = (account_id, f"{req.symbol}:{req.position_side.value}")
            old = self.positions.get(pk, D(0))
            signed = order.orig_qty if order.side == Side.BUY else -order.orig_qty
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
                ratio = min(max(self.partial_market_fill_ratio, D(0)), D(1))
                order.orig_qty *= ratio
            fill_px = self.symbol_prices.get(req.symbol, self.fill_price)
            self._fill_order(self._k(account_id, req.new_client_order_id), order, fill_px)
            order.status = "FILLED"
            self.orders[self._k(account_id, req.new_client_order_id)] = order
            self.placed_log.append((account_id, req.new_client_order_id))
            if failure == "503-after-fill":
                raise AsterError(
                    -1000,
                    "Unknown error after accepted MARKET.",
                    http_status=503,
                )
            return order
        # conditional: rest as NEW until price touches it
        self.orders[self._k(account_id, req.new_client_order_id)] = order
        self.placed_log.append((account_id, req.new_client_order_id))
        return order

    async def cancel_order(
        self,
        account_id: str,
        symbol: str,
        *,
        orig_client_order_id: str | None = None,
        order_id: int | None = None,
    ):
        key = self._k(account_id, orig_client_order_id or "")
        order = self.orders.get(key)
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
            account == account_id and side_key.startswith(f"{symbol}:") and qty != 0
            for (account, side_key), qty in self.positions.items()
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
            ps = PosSide.BOTH
            ps_str: str | None = None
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
