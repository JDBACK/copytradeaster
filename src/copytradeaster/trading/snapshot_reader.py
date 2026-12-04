"""Authoritative follower REST snapshot reader (balance, positionRisk, scoped openOrders)."""

from __future__ import annotations

import asyncio
from collections.abc import Callable, Collection
from decimal import Decimal

from copytradeaster.aster.trading_api import AsterClient
from copytradeaster.domain import models as dm
from copytradeaster.logging_utils import get_logger
from copytradeaster.master.projector import as_protective as as_protective
from copytradeaster.trading.leverage import LeverageManager

log = get_logger(__name__)
STOP_TYPES, TP_TYPES = ("STOP_MARKET", "STOP"), ("TAKE_PROFIT_MARKET", "TAKE_PROFIT")
SCOPED_OPEN_ORDERS_LIMIT, _ZERO = 40, Decimal(0)


def bot_owned(order) -> bool:
    return str(order.client_order_id).startswith("ct")


def pick_with_extras(orders: list, order_types: tuple[str, ...]):
    cands = sorted(
        (o for o in orders if o.type in order_types and bot_owned(o)), key=lambda o: o.update_time
    )
    if not cands:
        return None, ()
    return as_protective(cands[-1]), tuple(as_protective(o) for o in cands[:-1])


async def read_follower_snapshot(
    account_id: str,
    client: AsterClient,
    *,
    snapshot_scope: Collection[str] | None,
    leverage: LeverageManager | None,
    snapshot_observer: Callable[[dm.AccountState], None] | None,
) -> dm.AccountState:
    """Fetch authoritative follower balances, positions, and open protective orders."""
    available = equity = _ZERO
    for b in await client.balance(account_id):
        if b.asset == "USDT":
            available = b.available_balance
            equity = getattr(b, "balance", available) + getattr(b, "cross_un_pnl", _ZERO)
            break

    # Aster unscoped openOrders costs weight 40; fetch positionRisk (weight 5) first for scope.
    risk_rows = await client.position_risk(account_id)
    req = {s for r in (snapshot_scope or ()) if (s := str(r or "").strip().upper()) and s != "*"}
    open_syms = {str(p.symbol).strip().upper() for p in risk_rows if p.position_amt != 0}
    if req and len(eff := req | open_syms) < SCOPED_OPEN_ORDERS_LIMIT:
        syms = sorted(eff)
        batches = await asyncio.gather(*(client.open_orders(account_id, symbol=s) for s in syms))
        orders = [
            o
            for s, batch in zip(syms, batches, strict=True)
            for o in batch
            if str(getattr(o, "symbol", s)).strip().upper() == s
        ]
    else:
        orders = await client.open_orders(account_id)

    by_sym: dict[str, list] = {}
    for o in orders:
        by_sym.setdefault(o.symbol, []).append(o)

    positions: dict[dm.PositionKey, dm.PositionState] = {}
    levs_by_sym: dict[str, set[int]] = {}
    margins_by_sym: dict[str, set[str | None]] = {}
    for p in risk_rows:
        lev, margin = int(p.leverage), dm.normalize_margin_type(getattr(p, "margin_type", None))
        margins_by_sym.setdefault(p.symbol, set()).add(margin)
        if lev > 0:
            levs_by_sym.setdefault(p.symbol, set()).add(lev)
        key = dm.PositionKey(p.symbol, p.position_side)
        leg = [
            o
            for o in by_sym.get(p.symbol, [])
            if o.position_side in (key.pos_side, dm.PosSide.BOTH)
        ]
        if p.position_amt == 0 and key.pos_side == dm.PosSide.BOTH and not leg:
            continue
        stop, ex_stops = pick_with_extras(leg, STOP_TYPES)
        tp, ex_tps = pick_with_extras(leg, TP_TYPES)
        upnl, iso = getattr(p, "un_realized_profit", _ZERO), getattr(p, "isolated_margin", None)
        vals = (p.position_amt, p.entry_price, lev, p.mark_price, p.liquidation_price)
        positions[key] = dm.PositionState(key, *vals, stop, tp, ex_stops, ex_tps, upnl, margin, iso)

    conditional = STOP_TYPES + TP_TYPES
    for o in orders:
        if o.type not in conditional or not bot_owned(o):
            continue
        key = dm.PositionKey(o.symbol, o.position_side)
        if key in positions:
            continue
        leg = [x for x in by_sym.get(o.symbol, []) if x.position_side == o.position_side]
        stop, ex_stops = pick_with_extras(leg, STOP_TYPES)
        tp, ex_tps = pick_with_extras(leg, TP_TYPES)
        positions[key] = dm.PositionState(
            key, _ZERO, _ZERO, 0, _ZERO, _ZERO, stop, tp, ex_stops, ex_tps
        )

    sym_levs = {s: next(iter(v)) for s, v in levs_by_sym.items() if len(v) == 1}
    sym_margins = {
        s: next(iter(v)) for s, v in margins_by_sym.items() if len(v) == 1 and None not in v
    }
    if leverage is not None and sym_levs:
        leverage.observe(account_id, sym_levs)

    raw_orders = [o.model_dump() for o in orders]
    state = dm.AccountState(
        account_id, available, positions, raw_orders, sym_levs, equity, sym_margins
    )
    if snapshot_observer is not None:
        try:
            snapshot_observer(state)
        except Exception:
            log.exception("follower snapshot observer failed account_id=%s", account_id)
    return state
