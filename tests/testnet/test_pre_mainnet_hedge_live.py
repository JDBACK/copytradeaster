"""Package G: HEDGE live matrix (pre-mainnet, REAL testnet only)."""

from __future__ import annotations

import asyncio
import contextlib
import os
import time
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from decimal import Decimal as D
from pathlib import Path
from typing import Any

import httpx
import pytest

from copytradeaster.app import App
from copytradeaster.aster.trading_api import PlaceOrderRequest
from copytradeaster.domain.models import PosSide, Side
from tests.testnet.support import live_matrix as _lm

pytestmark = [
    pytest.mark.testnet,
    pytest.mark.skipif(
        os.environ.get("CT_TESTNET") != "1", reason="signed testnet runs require CT_TESTNET=1"
    ),
]

SYMBOL, QTY, QTY_BIG = _lm.SYMBOL, _lm.QTY, D("0.004")


async def _reduce_master_leg(client: Any, leg: PosSide, qty: D, tag: str) -> None:
    close_side = Side.SELL if leg == PosSide.LONG else Side.BUY
    await client.place_order(
        "main",
        PlaceOrderRequest(
            symbol=SYMBOL,
            side=close_side,
            type="MARKET",
            quantity=qty,
            reduce_only=False,
            position_side=leg,
            new_client_order_id=f"{tag}-red-{time.time_ns()}"[:36],
            new_order_resp_type="RESULT",
        ),
    )


async def _cancel_master_leg_stops(client: Any, leg: PosSide) -> None:
    for order in await client.open_orders("main", SYMBOL):
        if order.position_side == leg and order.type.startswith("STOP"):
            with contextlib.suppress(Exception):
                await client.cancel_order(
                    "main", SYMBOL, orig_client_order_id=order.client_order_id
                )


async def _flatten_retry(client: Any, account_id: str) -> None:
    for attempt in range(6):
        try:
            await _lm.flatten_account(client, account_id, symbol=SYMBOL)
            await asyncio.sleep(0.8)
            remaining = await client.position_risk(account_id, SYMBOL)
            orders = await client.open_orders(account_id, SYMBOL)
            if (
                not any(p.symbol == SYMBOL and p.position_amt != 0 for p in remaining)
                and not orders
            ):
                return
        except Exception:
            if attempt == 5:
                raise
        await asyncio.sleep(0.5 * (attempt + 1))
    raise AssertionError(f"{account_id} failed to flatten on {SYMBOL}")


@asynccontextmanager
async def _hedge_session(
    tmp_path: Path, name: str, *, flatten_on_exit: bool = True
) -> AsyncIterator[tuple[App, Any, str]]:
    settings, followers = await _lm.prepare_scratch(tmp_path, name, max_followers=1)
    if settings.position_mode != "HEDGE":
        pytest.fail(f"Package G requires CT_POSITION_MODE=HEDGE, got {settings.position_mode!r}")
    (fid,) = followers
    app = await _lm.start_app(settings)
    audit_http = httpx.AsyncClient(timeout=30.0)
    audit = _lm.audit_client(app, audit_http)
    account_ids = ["main", fid]
    try:
        yield app, audit, fid
    finally:
        if flatten_on_exit:
            with contextlib.suppress(Exception):
                await _flatten_retry(app.master_client, "main")
            with contextlib.suppress(Exception):
                await asyncio.sleep(3.0)
            with contextlib.suppress(Exception):
                await _flatten_retry(app.master_client, fid)
            with contextlib.suppress(Exception):
                await app.stop()
            try:
                with contextlib.suppress(Exception):
                    await app.db.connect()
                await _lm.assert_flat(audit, account_ids, symbol=SYMBOL)
            finally:
                with contextlib.suppress(Exception):
                    await audit_http.aclose()
                with contextlib.suppress(Exception):
                    await app.db.close()
        else:
            with contextlib.suppress(Exception):
                await app.stop()
            with contextlib.suppress(Exception):
                await audit_http.aclose()


async def _stable_leg_qtys(app: App, audit: Any, fid: str, what: str) -> tuple[D, D]:
    await app.projector.rebuild_full(app.master_client, "main")
    await app.reconcile_follower(fid, reason="pm-hedge-baseline")
    await app.executor.wait_until_idle(fid)
    holder: dict[str, D] = {}

    async def settled() -> tuple[bool, str]:
        long_qty = await _lm.leg_qty(audit, fid, PosSide.LONG)
        short_qty = await _lm.leg_qty(audit, fid, PosSide.SHORT)
        prev = (holder.get("long"), holder.get("short"))
        holder["long"], holder["short"] = long_qty, short_qty
        return (
            long_qty > 0 and short_qty < 0 and prev == (long_qty, short_qty),
            f"long={long_qty} short={short_qty}",
        )

    await _lm.wait_stable(settled, what=what)
    return holder["long"], holder["short"]


async def _economic_sends(app: App, account_id: str) -> int:
    rows = await app.db.fetchall(
        "SELECT status FROM execution_commands WHERE account_id = ? AND status IN "
        "('SUBMITTED','CONFIRMED')",
        (account_id,),
    )
    return len(rows)


async def test_hedge_precheck_flat(tmp_path: Path) -> None:
    async with _hedge_session(tmp_path, "pm-g0", flatten_on_exit=False) as (_app, audit, fid):
        await _lm.assert_flat(audit, ["main", fid], symbol=SYMBOL)


async def test_hedge_long_and_short_together(tmp_path: Path) -> None:
    async with _hedge_session(tmp_path, "pm-g1") as (app, audit, fid):
        await _lm.open_master_leg(app.master_client, PosSide.LONG, QTY, "pm-g1")
        await _lm.open_master_leg(app.master_client, PosSide.SHORT, QTY, "pm-g1")

        async def both_legs() -> tuple[bool, str]:
            long_qty = await _lm.leg_qty(audit, fid, PosSide.LONG)
            short_qty = await _lm.leg_qty(audit, fid, PosSide.SHORT)
            long_stops = len(await _lm.follower_stops(audit, fid, leg=PosSide.LONG))
            short_stops = len(await _lm.follower_stops(audit, fid, leg=PosSide.SHORT))
            ok = long_qty > 0 and short_qty < 0 and long_stops >= 1 and short_stops >= 1
            return ok, f"long={long_qty}/{long_stops} short={short_qty}/{short_stops}"

        await _lm.wait_stable(both_legs, what="follower LONG+SHORT legs with stops")
        sends = await _economic_sends(app, fid)
        assert sends >= 2, f"expected >=2 economic sends for two legs, got {sends}"


async def test_hedge_different_fills(tmp_path: Path) -> None:
    async with _hedge_session(tmp_path, "pm-g2") as (app, audit, fid):
        await _lm.open_master_leg(
            app.master_client, PosSide.LONG, QTY, "pm-g2", stop_distance=D("1600")
        )
        await _lm.open_master_leg(
            app.master_client, PosSide.SHORT, QTY, "pm-g2", stop_distance=D("600")
        )

        async def asymmetric() -> tuple[bool, str]:
            long_qty = await _lm.leg_qty(audit, fid, PosSide.LONG)
            short_qty = await _lm.leg_qty(audit, fid, PosSide.SHORT)
            return (
                long_qty > 0 and short_qty < 0 and abs(short_qty) > abs(long_qty),
                f"long={long_qty} short={short_qty}",
            )

        await _lm.wait_stable(asymmetric, what="follower asymmetric LONG/SHORT legs")


async def test_hedge_stop_per_leg_replace(tmp_path: Path) -> None:
    async with _hedge_session(tmp_path, "pm-g3") as (app, audit, fid):
        await _lm.open_master_leg(app.master_client, PosSide.LONG, QTY, "pm-g3")
        short_info = await _lm.open_master_leg(app.master_client, PosSide.SHORT, QTY, "pm-g3")

        async def stops_ok() -> tuple[bool, str]:
            long_stops = await _lm.follower_stops(audit, fid, leg=PosSide.LONG)
            short_stops = await _lm.follower_stops(audit, fid, leg=PosSide.SHORT)
            ok = (
                len(long_stops) >= 1
                and len(short_stops) >= 1
                and all(s.side == Side.SELL for s in long_stops)
                and all(s.side == Side.BUY for s in short_stops)
            )
            lside, sside = [str(s.side) for s in long_stops], [str(s.side) for s in short_stops]
            return ok, f"long={lside} short={sside}"

        await _lm.wait_stable(stops_ok, what="per-leg stops on correct sides")
        long_before = {
            (s.client_order_id, s.stop_price)
            for s in await _lm.follower_stops(audit, fid, leg=PosSide.LONG)
        }
        await _cancel_master_leg_stops(app.master_client, PosSide.SHORT)
        short_pos = next(
            p
            for p in await app.master_client.position_risk("main", SYMBOL)
            if p.position_side == PosSide.SHORT and p.position_amt != 0
        )
        tighter = (short_pos.entry_price + D("400")).quantize(D("0.1"))
        await app.master_client.place_order(
            "main",
            PlaceOrderRequest(
                symbol=SYMBOL,
                side=Side.BUY,
                type="STOP_MARKET",
                quantity=abs(short_pos.position_amt),
                stop_price=tighter,
                reduce_only=False,
                position_side=PosSide.SHORT,
                working_type="MARK_PRICE",
                new_client_order_id=f"pm-g3-rstop-{time.time_ns()}"[:36],
            ),
        )

        async def replaced() -> tuple[bool, str]:
            short_stops = await _lm.follower_stops(audit, fid, leg=PosSide.SHORT)
            long_now = {
                (s.client_order_id, s.stop_price)
                for s in await _lm.follower_stops(audit, fid, leg=PosSide.LONG)
            }
            ok = (
                len(short_stops) >= 1
                and all(s.side == Side.BUY for s in short_stops)
                and long_now == long_before
                and short_info["stop_price"] not in [s.stop_price for s in short_stops]
            )
            return (
                ok,
                f"short={[s.stop_price for s in short_stops]} stable={long_now == long_before}",
            )

        await _lm.wait_stable(replaced, what="SHORT stop replaced, LONG stop stable")


async def test_hedge_leverage_update_keeps_legs(tmp_path: Path) -> None:
    async with _hedge_session(tmp_path, "pm-g4") as (app, audit, fid):
        await _lm.open_master_leg(app.master_client, PosSide.LONG, QTY, "pm-g4")
        await _lm.open_master_leg(app.master_client, PosSide.SHORT, QTY, "pm-g4")
        long_before, short_before = await _stable_leg_qtys(
            app, audit, fid, "follower LONG+SHORT legs settled"
        )
        stops_before = (
            len(await _lm.follower_stops(audit, fid, leg=PosSide.LONG)),
            len(await _lm.follower_stops(audit, fid, leg=PosSide.SHORT)),
        )
        q_mkt = (
            "SELECT command_key FROM execution_commands "
            "WHERE account_id = ? AND kind LIKE 'MARKET%'"
        )
        market_before = await app.db.fetchall(q_mkt, (fid,))
        master_rows = await app.master_client.position_risk("main", SYMBOL)
        master_lev = next((p.leverage for p in master_rows if p.position_side == PosSide.LONG), 20)
        await app.master_client.set_leverage("main", SYMBOL, 10 if master_lev != 10 else 5)

        async def legs_undisturbed() -> tuple[bool, str]:
            long_qty = await _lm.leg_qty(audit, fid, PosSide.LONG)
            short_qty = await _lm.leg_qty(audit, fid, PosSide.SHORT)
            long_stops = len(await _lm.follower_stops(audit, fid, leg=PosSide.LONG))
            short_stops = len(await _lm.follower_stops(audit, fid, leg=PosSide.SHORT))
            market_now = await app.db.fetchall(q_mkt, (fid,))
            ok = (
                long_qty == long_before
                and short_qty == short_before
                and (long_stops, short_stops) == stops_before
                and len(market_now) == len(market_before)
            )
            return ok, (
                f"long={long_qty} short={short_qty} stops={(long_stops, short_stops)} "
                f"market_cmds={len(market_now)}"
            )

        await _lm.wait_stable(legs_undisturbed, what="master leverage change, legs undisturbed")


async def test_hedge_partial_close_one_leg(tmp_path: Path) -> None:
    async with _hedge_session(tmp_path, "pm-g5") as (app, audit, fid):
        await _lm.open_master_leg(app.master_client, PosSide.LONG, QTY_BIG, "pm-g5")
        await _lm.open_master_leg(app.master_client, PosSide.SHORT, QTY_BIG, "pm-g5")
        long_before, short_before = await _stable_leg_qtys(
            app, audit, fid, "follower LONG+SHORT legs settled"
        )
        master_long = await _lm.leg_qty(audit, "main", PosSide.LONG)
        await _reduce_master_leg(app.master_client, PosSide.LONG, abs(master_long) / 2, "pm-g5")

        async def partial() -> tuple[bool, str]:
            long_qty = await _lm.leg_qty(audit, fid, PosSide.LONG)
            short_qty = await _lm.leg_qty(audit, fid, PosSide.SHORT)
            short_stops = len(await _lm.follower_stops(audit, fid, leg=PosSide.SHORT))
            ok = D("0") < long_qty < long_before and short_qty == short_before and short_stops >= 1
            return ok, f"long={long_before}->{long_qty} short={short_qty}/{short_stops}"

        await _lm.wait_stable(partial, what="LONG leg shrunk, SHORT leg untouched")


async def test_hedge_close_one_leg_keeps_other(tmp_path: Path) -> None:
    async with _hedge_session(tmp_path, "pm-g6") as (app, audit, fid):
        await _lm.open_master_leg(app.master_client, PosSide.LONG, QTY, "pm-g6")
        await _lm.open_master_leg(app.master_client, PosSide.SHORT, QTY, "pm-g6")
        _long_before, short_before = await _stable_leg_qtys(
            app, audit, fid, "follower LONG+SHORT legs settled"
        )
        master_long = await _lm.leg_qty(audit, "main", PosSide.LONG)
        await _cancel_master_leg_stops(app.master_client, PosSide.LONG)
        await _reduce_master_leg(app.master_client, PosSide.LONG, abs(master_long), "pm-g6")

        async def long_gone() -> tuple[bool, str]:
            long_qty = await _lm.leg_qty(audit, fid, PosSide.LONG)
            long_stops = len(await _lm.follower_stops(audit, fid, leg=PosSide.LONG))
            short_qty = await _lm.leg_qty(audit, fid, PosSide.SHORT)
            short_stops = len(await _lm.follower_stops(audit, fid, leg=PosSide.SHORT))
            ok = (
                long_qty == 0 and long_stops == 0 and short_qty == short_before and short_stops >= 1
            )
            return ok, f"long={long_qty}/{long_stops} short={short_qty}/{short_stops}"

        await _lm.wait_stable(long_gone, what="LONG leg flat, SHORT leg intact")
