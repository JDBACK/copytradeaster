"""Authoritative follower REST snapshot reader (balance, positionRisk, scoped openOrders)."""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable, Collection
from decimal import Decimal
from typing import Any

from copytradeaster.aster.trading_api import AsterClient, AsterError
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


async def _gather_cancel_on_error(*coros: Awaitable[Any]) -> list[Any]:
    """Run coroutines concurrently, cancelling and draining siblings before raising."""
    if not coros:
        return []
    tasks = [asyncio.create_task(coro) for coro in coros]
    try:
        return list(await asyncio.gather(*tasks))
    except BaseException:
        for task in tasks:
            if not task.done():
                task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
        raise


async def read_follower_snapshot(
    account_id: str,
    client: AsterClient,
    *,
    snapshot_scope: Collection[str] | None,
    leverage: LeverageManager | None,
    snapshot_observer: Callable[[dm.AccountState], None] | None,
    known_symbols: Collection[str] | None = None,
    scoped_only: bool = False,
) -> dm.AccountState:
    """Fetch authoritative follower balances, positions, and open protective orders."""
    balances, risk_rows = await _gather_cancel_on_error(
        client.balance(account_id), client.position_risk(account_id)
    )
    available, equity, has_total_mb = _ZERO, _ZERO, False
    for b in balances:
        if b.asset == "USDT":
            available = b.available_balance
            total_mb = getattr(b, "total_margin_balance", None)
            if total_mb is not None:
                equity, has_total_mb = Decimal(str(total_mb)), True
            else:
                equity = getattr(b, "balance", available) + getattr(b, "cross_un_pnl", _ZERO)
            break

    req = {s for r in (snapshot_scope or ()) if (s := str(r or "").strip().upper()) and s != "*"}
    if req or scoped_only:
        open_syms = {str(p.symbol).strip().upper() for p in risk_rows if p.position_amt != 0}
        known = (
            {s for r in known_symbols if (s := str(r or "").strip().upper())}
            if known_symbols
            else None
        )
        eff = (req & known if known is not None else req) | open_syms
        if not eff:
            orders = []
        elif len(eff) < SCOPED_OPEN_ORDERS_LIMIT:
            syms = sorted(eff)

            async def _fetch_sym(sym: str) -> list:
                try:
                    return await client.open_orders(account_id, symbol=sym)
                except AsterError as exc:
                    if exc.code == -1121 and sym not in open_syms:
                        log.warning(
                            "skipping openOrders for unsupported symbol=%s account_id=%s (-1121)",
                            sym,
                            account_id,
                        )
                        return []
                    raise

            batches = await _gather_cancel_on_error(*(_fetch_sym(s) for s in syms))
            orders = [
                o
                for s, batch in zip(syms, batches, strict=True)
                for o in batch
                if str(getattr(o, "symbol", s)).strip().upper() == s
            ]
        else:
            orders = await client.open_orders(account_id)
    else:
        orders = await client.open_orders(account_id)

    by_sym: dict[str, list] = {}
    for o in orders:
        by_sym.setdefault(o.symbol, []).append(o)

    positions: dict[dm.PositionKey, dm.PositionState] = {}
    levs_by_sym: dict[str, set[int]] = {}
    margins_by_sym: dict[str, set[str | None]] = {}
    symbol_marks: dict[str, Decimal] = {}
    for p in risk_rows:
        lev, margin = int(p.leverage), dm.normalize_margin_type(getattr(p, "margin_type", None))
        margins_by_sym.setdefault(p.symbol, set()).add(margin)
        if lev > 0:
            levs_by_sym.setdefault(p.symbol, set()).add(lev)
        if (mk := getattr(p, "mark_price", None)) is not None and mk > 0:
            symbol_marks[p.symbol] = mk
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
        iso_wallet = getattr(p, "isolated_wallet", None)
        vals = (p.position_amt, p.entry_price, lev, p.mark_price, p.liquidation_price)
        positions[key] = dm.PositionState(
            key,
            *vals,
            stop,
            tp,
            ex_stops,
            ex_tps,
            upnl,
            margin,
            iso,
            isolated_wallet=iso_wallet,
        )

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
    if not has_total_mb:
        equity += sum(
            (
                pos.unrealized_profit
                for pos in positions.values()
                if pos.qty != 0 and pos.margin_type == "ISOLATED"
            ),
            _ZERO,
        )

    raw_orders = [o.model_dump() for o in orders]
    state = dm.AccountState(
        account_id, available, positions, raw_orders, sym_levs, equity, sym_margins, symbol_marks
    )
    if snapshot_observer is not None:
        try:
            snapshot_observer(state)
        except Exception:
            log.exception("follower snapshot observer failed account_id=%s", account_id)
    return state
