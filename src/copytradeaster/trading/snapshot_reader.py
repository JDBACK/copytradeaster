"""Authoritative follower REST snapshot reader (balance + positionRisk + scoped openOrders).

Fetches ``position_risk()`` BEFORE ``open_orders()`` so scoped sweeps always
cover ``requested_scope | open_position_symbols`` — preserving 100% protective
stop visibility for account-budget checks while avoiding weight-40 unscoped
``openOrders`` calls on the hot path.
"""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable, Collection
from decimal import Decimal
from typing import Any

from copytradeaster.aster.trading_api import AsterClient, AsterError
from copytradeaster.domain.models import (
    AccountState,
    PositionKey,
    PositionState,
    PosSide,
    ProtectiveOrder,
    normalize_margin_type,
)
from copytradeaster.logging_utils import get_logger
from copytradeaster.trading.leverage import LeverageManager

log = get_logger(__name__)

STOP_TYPES = ("STOP_MARKET", "STOP")
TP_TYPES = ("TAKE_PROFIT_MARKET", "TAKE_PROFIT")
SCOPED_OPEN_ORDERS_LIMIT = 40


def bot_owned(order) -> bool:
    """Follower orders owned by this engine use Executor's reserved prefix."""
    return str(order.client_order_id).startswith("ct")


def as_protective(order) -> ProtectiveOrder:
    return ProtectiveOrder(
        client_order_id=str(order.client_order_id),
        order_id=int(order.order_id),
        type=str(order.type),
        side=order.side,
        stop_price=order.stop_price,
        reduce_only=bool(order.reduce_only),
        close_position=bool(order.close_position),
        working_type=str(order.working_type),
        orig_qty=order.orig_qty,
    )


def pick_with_extras(orders: list, order_types: tuple[str, ...]):
    """Newest protective order of the slot plus every duplicate beyond it."""
    candidates = sorted(
        (o for o in orders if o.type in order_types and bot_owned(o)),
        key=lambda o: o.update_time,
    )
    if not candidates:
        return None, ()
    return as_protective(candidates[-1]), tuple(as_protective(o) for o in candidates[:-1])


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
    snapshot_observer: Callable[[AccountState], None] | None,
    known_symbols: Collection[str] | None = None,
    scoped_only: bool = False,
) -> AccountState:
    """Fetch authoritative follower balances, positions, and open protective orders."""
    # Fetch balance() and position_risk() concurrently (both are independent
    # signed USER_DATA reads; NonceStore serializes strictly monotonic nonce
    # allocation under Database.write_lock), keeping position_risk() strictly
    # BEFORE scoped open_orders() so every currently open follower position
    # retains 100% protective stop visibility. Sibling tasks are cancelled and
    # drained on error so no signed request outlives fr.lock / mutation_context.
    balances, risk_rows = await _gather_cancel_on_error(
        client.balance(account_id),
        client.position_risk(account_id),
    )
    available = Decimal(0)
    equity = Decimal(0)
    has_total_margin_balance = False
    for b in balances:
        if b.asset == "USDT":
            available = b.available_balance
            total_margin_balance = getattr(b, "total_margin_balance", None)
            if total_margin_balance is not None:
                equity = Decimal(str(total_margin_balance))
                has_total_margin_balance = True
            else:
                equity = getattr(b, "balance", available) + getattr(b, "cross_un_pnl", Decimal(0))
            break

    normalized_scope = (
        {
            str(symbol).strip().upper()
            for symbol in snapshot_scope
            if str(symbol or "").strip() and str(symbol or "").strip() != "*"
        }
        if snapshot_scope
        else set()
    )
    if normalized_scope or scoped_only:
        open_pos_symbols = {str(p.symbol).strip().upper() for p in risk_rows if p.position_amt != 0}
        normalized_known = (
            {str(symbol).strip().upper() for symbol in known_symbols if str(symbol or "").strip()}
            if known_symbols
            else None
        )
        filtered_scope = (
            normalized_scope & normalized_known
            if normalized_known is not None
            else normalized_scope
        )
        effective_scope = filtered_scope | open_pos_symbols
        if not effective_scope:
            orders = []
        elif len(effective_scope) < SCOPED_OPEN_ORDERS_LIMIT:
            sorted_scope = sorted(effective_scope)

            async def _fetch_symbol_orders(symbol: str) -> list:
                try:
                    return await client.open_orders(account_id, symbol=symbol)
                except AsterError as exc:
                    if exc.code == -1121 and symbol not in open_pos_symbols:
                        log.warning(
                            "skipping openOrders for unsupported symbol=%s account_id=%s"
                            " (aster_-1121)",
                            symbol,
                            account_id,
                        )
                        return []
                    raise

            batches = await _gather_cancel_on_error(
                *(_fetch_symbol_orders(symbol) for symbol in sorted_scope)
            )
            orders = [
                order
                for symbol, batch in zip(sorted_scope, batches, strict=True)
                for order in batch
                if str(getattr(order, "symbol", symbol)).strip().upper() == symbol
            ]
        else:
            orders = await client.open_orders(account_id)
    else:
        orders = await client.open_orders(account_id)

    orders_by_symbol: dict[str, list] = {}
    for o in orders:
        orders_by_symbol.setdefault(o.symbol, []).append(o)

    positions: dict[PositionKey, PositionState] = {}
    leverages_by_symbol: dict[str, set[int]] = {}
    margins_by_symbol: dict[str, set[str | None]] = {}
    symbol_mark_prices: dict[str, Decimal] = {}
    for p in risk_rows:
        lev = int(p.leverage)
        margin_type = normalize_margin_type(getattr(p, "margin_type", None))
        margins_by_symbol.setdefault(p.symbol, set()).add(margin_type)
        if lev > 0:
            leverages_by_symbol.setdefault(p.symbol, set()).add(lev)
        mark_val = getattr(p, "mark_price", None)
        if mark_val is not None and mark_val > 0:
            symbol_mark_prices[p.symbol] = mark_val
        key = PositionKey(symbol=p.symbol, pos_side=p.position_side)
        leg_orders = [
            o
            for o in orders_by_symbol.get(p.symbol, [])
            if o.position_side in (key.pos_side, PosSide.BOTH)
        ]
        if p.position_amt == 0 and key.pos_side == PosSide.BOTH and not leg_orders:
            continue
        stop, extra_stops = pick_with_extras(leg_orders, STOP_TYPES)
        tp, extra_tps = pick_with_extras(leg_orders, TP_TYPES)
        positions[key] = PositionState(
            key=key,
            qty=p.position_amt,
            entry_price=p.entry_price,
            leverage=lev,
            mark_price=p.mark_price,
            liquidation_price=p.liquidation_price,
            stop=stop,
            take_profit=tp,
            extra_stops=extra_stops,
            extra_tps=extra_tps,
            unrealized_profit=getattr(p, "un_realized_profit", Decimal(0)),
            margin_type=margin_type,
            isolated_margin=getattr(p, "isolated_margin", None),
            isolated_wallet=getattr(p, "isolated_wallet", None),
        )

    conditional_types = STOP_TYPES + TP_TYPES
    for o in orders:
        if o.type not in conditional_types or not bot_owned(o):
            continue
        key = PositionKey(symbol=o.symbol, pos_side=o.position_side)
        if key in positions:
            continue
        leg_orders = [
            x for x in orders_by_symbol.get(o.symbol, []) if x.position_side == o.position_side
        ]
        stop, extra_stops = pick_with_extras(leg_orders, STOP_TYPES)
        tp, extra_tps = pick_with_extras(leg_orders, TP_TYPES)
        positions[key] = PositionState(
            key=key,
            qty=Decimal(0),
            entry_price=Decimal(0),
            leverage=0,
            mark_price=Decimal(0),
            liquidation_price=Decimal(0),
            stop=stop,
            take_profit=tp,
            extra_stops=extra_stops,
            extra_tps=extra_tps,
        )

    symbol_leverages = {
        symbol: next(iter(values))
        for symbol, values in leverages_by_symbol.items()
        if len(values) == 1
    }
    symbol_margin_types = {
        symbol: next(iter(values))
        for symbol, values in margins_by_symbol.items()
        if len(values) == 1 and None not in values
    }
    if leverage is not None and symbol_leverages:
        leverage.observe(account_id, symbol_leverages)

    if not has_total_margin_balance:
        isolated_un_pnl = sum(
            (
                pos.unrealized_profit
                for pos in positions.values()
                if pos.qty != 0 and pos.margin_type == "ISOLATED"
            ),
            Decimal(0),
        )
        equity += isolated_un_pnl

    state = AccountState(
        account_id=account_id,
        available_usdt=available,
        equity_usdt=equity,
        positions=positions,
        symbol_leverages=symbol_leverages,
        symbol_margin_types=symbol_margin_types,
        symbol_mark_prices=symbol_mark_prices,
        open_orders=[o.model_dump() for o in orders],
    )
    if snapshot_observer is not None:
        try:
            snapshot_observer(state)
        except Exception:  # noqa: BLE001 - presentation cannot break reconciliation
            log.exception("follower snapshot observer failed account_id=%s", account_id)
    return state


__all__ = [
    "SCOPED_OPEN_ORDERS_LIMIT",
    "STOP_TYPES",
    "TP_TYPES",
    "as_protective",
    "bot_owned",
    "pick_with_extras",
    "read_follower_snapshot",
]
