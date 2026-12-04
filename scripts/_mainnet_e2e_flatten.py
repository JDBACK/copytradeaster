"""Independent Mainnet REST equity reader, multi-round flatten, and 3-round flat audit."""

from __future__ import annotations

import asyncio
import contextlib
import time
from decimal import Decimal as D
from typing import Any

from _mainnet_e2e_guards import WATCHED_SYMBOLS, FlatAuditResult, FlattenVerificationError

from copytradeaster.aster.trading_api import PlaceOrderRequest
from copytradeaster.domain.models import PosSide, Side, normalize_margin_type


async def compute_total_equity_usdt(client: Any, account_id: str) -> tuple[D, D]:
    """Return ``(total_equity_usdt, wallet_balance_usdt)`` from live REST."""
    balances = await client.balance(account_id)
    usdt = next((b for b in balances if str(b.asset).upper() == "USDT"), None)
    if usdt is None:
        return D("0"), D("0")
    wallet = D(str(usdt.balance))
    cross_un_pnl = D(str(getattr(usdt, "cross_un_pnl", D("0"))))
    positions = await client.position_risk(account_id)
    iso_un_pnl = sum(
        (
            D(str(p.un_realized_profit))
            for p in positions
            if p.position_amt != 0 and normalize_margin_type(p.margin_type) == "ISOLATED"
        ),
        D("0"),
    )
    return wallet + cross_un_pnl + iso_un_pnl, wallet


async def _collect_all_open_orders(
    client: Any, account_id: str, watched_symbols: tuple[str, ...]
) -> list[Any]:
    """Read open orders across all symbols, falling back to per-symbol reads."""
    seen: dict[tuple[str, int, str], Any] = {}
    try:
        for order in await client.open_orders(account_id):
            seen[(order.symbol, int(order.order_id), str(order.client_order_id))] = order
    except Exception:
        pass
    for sym in watched_symbols:
        with contextlib.suppress(Exception):
            for order in await client.open_orders(account_id, symbol=sym):
                seen[(order.symbol, int(order.order_id), str(order.client_order_id))] = order
    return list(seen.values())


async def flatten_all_mainnet_positions(
    client: Any,
    account_id: str,
    *,
    watched_symbols: tuple[str, ...] = WATCHED_SYMBOLS,
    max_rounds: int = 5,
    verification_rounds: int = 3,
    sleep_s: float = 0.8,
) -> FlatAuditResult:
    """Unconditionally cancel ALL open orders and close ALL positions via raw REST.

    Executes up to ``max_rounds`` cancel+close passes, followed by
    ``verification_rounds`` independent clean checks confirming ZERO open
    positions and ZERO open orders across every symbol + ``watched_symbols``.
    """
    canceled_ids: list[int] = []
    closed_positions: list[dict[str, str]] = []
    flatten_rounds = 0

    for attempt in range(1, max_rounds + 1):
        flatten_rounds = attempt
        open_orders = await _collect_all_open_orders(client, account_id, watched_symbols)
        for order in open_orders:
            coid = str(getattr(order, "client_order_id", "") or "")
            oid = int(getattr(order, "order_id", 0) or 0)
            with contextlib.suppress(Exception):
                if coid:
                    await client.cancel_order(account_id, order.symbol, orig_client_order_id=coid)
                else:
                    await client.cancel_order(account_id, order.symbol, order_id=oid)
                if oid and oid not in canceled_ids:
                    canceled_ids.append(oid)

        positions = await client.position_risk(account_id)
        nonzero = [p for p in positions if p.position_amt != 0]
        for pos in nonzero:
            close_side = Side.SELL if pos.position_amt > 0 else Side.BUY
            req = PlaceOrderRequest(
                symbol=pos.symbol,
                side=close_side,
                type="MARKET",
                quantity=abs(pos.position_amt),
                reduce_only=pos.position_side == PosSide.BOTH,
                position_side=pos.position_side,
                new_client_order_id=f"mnet-flat-{attempt}-{time.time_ns()}"[:36],
                new_order_resp_type="RESULT",
            )
            with contextlib.suppress(Exception):
                res = await client.place_order(account_id, req)
                closed_positions.append(
                    {
                        "symbol": pos.symbol,
                        "pos_side": pos.position_side.value,
                        "qty": str(abs(pos.position_amt)),
                        "order_id": str(getattr(res, "order_id", "")),
                    }
                )

        if not open_orders and not nonzero:
            break
        if sleep_s > 0:
            await asyncio.sleep(sleep_s)

    return await verify_all_flat_mainnet(
        client,
        account_id,
        watched_symbols=watched_symbols,
        verification_rounds=verification_rounds,
        sleep_s=min(sleep_s, 0.5),
        flatten_rounds=flatten_rounds,
        canceled_order_ids=canceled_ids,
        closed_positions=closed_positions,
    )


async def verify_all_flat_mainnet(
    client: Any,
    account_id: str,
    *,
    watched_symbols: tuple[str, ...] = WATCHED_SYMBOLS,
    verification_rounds: int = 3,
    sleep_s: float = 0.5,
    flatten_rounds: int = 0,
    canceled_order_ids: list[int] | None = None,
    closed_positions: list[dict[str, str]] | None = None,
) -> FlatAuditResult:
    """Run ``verification_rounds`` independent signed checks proving 100% FLAT."""
    remaining_positions: list[dict[str, str]] = []
    remaining_orders: list[dict[str, Any]] = []
    rounds_done = 0

    for idx in range(1, max(1, verification_rounds) + 1):
        rounds_done = idx
        positions = await client.position_risk(account_id)
        remaining_positions = [
            {
                "symbol": p.symbol,
                "pos_side": p.position_side.value,
                "qty": str(p.position_amt),
            }
            for p in positions
            if p.position_amt != 0
        ]
        # Also verify every watched symbol explicitly so empty global responses cannot hide legs.
        for sym in watched_symbols:
            for p in await client.position_risk(account_id, sym):
                if p.position_amt != 0:
                    entry = {
                        "symbol": p.symbol,
                        "pos_side": p.position_side.value,
                        "qty": str(p.position_amt),
                    }
                    if entry not in remaining_positions:
                        remaining_positions.append(entry)

        orders = await _collect_all_open_orders(client, account_id, watched_symbols)
        remaining_orders = [
            {
                "symbol": o.symbol,
                "pos_side": o.position_side.value,
                "type": o.type,
                "order_id": int(o.order_id),
                "client_order_id": str(o.client_order_id),
            }
            for o in orders
        ]
        if remaining_positions or remaining_orders:
            raise FlattenVerificationError(
                f"Account {account_id} NOT FLAT on verification round {idx}: "
                f"positions={remaining_positions} orders={remaining_orders}"
            )
        if idx < verification_rounds and sleep_s > 0:
            await asyncio.sleep(sleep_s)

    return FlatAuditResult(
        is_flat=True,
        flatten_rounds=flatten_rounds,
        verification_rounds=rounds_done,
        canceled_order_ids=list(canceled_order_ids or ()),
        closed_positions=list(closed_positions or ()),
        remaining_positions=[],
        remaining_orders=[],
        watched_symbols_checked=list(watched_symbols),
    )
