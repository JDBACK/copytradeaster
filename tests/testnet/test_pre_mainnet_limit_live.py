"""Package C: LIMIT live matrix (pre-mainnet, REAL testnet only)."""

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

SYMBOL, QTY, QTY_TOTAL = _lm.SYMBOL, _lm.QTY, D("0.006")


@asynccontextmanager
async def _limit_session(
    tmp_path: Path, name: str, *, max_followers: int = 2
) -> AsyncIterator[_lm.LiveMatrixSession]:
    async with _lm.live_matrix_session(tmp_path, name, max_followers=max_followers) as s:
        for aid in s.accounts:
            await _lm.flatten_account(s.app.master_client, aid)
        await _lm.wait_for(lambda: _lm.ready_flag(s.app), 90, "READY after pre-flatten")
        yield s


async def _mark_price(client: Any) -> D:
    for row in await client.position_risk("main", SYMBOL):
        if row.mark_price > 0:
            return row.mark_price
    pytest.skip("no live mark price on testnet positionRisk")


async def _tick_size(client: Any) -> D:
    return (await client.exchange_info(force=True)).tradable_filters()[SYMBOL].tick_size


def _snap_down(px: D, tick: D) -> D:
    return (px // tick) * tick


def _snap_up(px: D, tick: D) -> D:
    stepped = (px // tick) * tick
    return stepped if stepped == px else stepped + tick


async def _place_limit(
    client: Any, side: Side, qty: D, price: D, pos_side: PosSide, tag: str
) -> str:
    coid = f"{tag}-{time.time_ns()}"[:36]
    await client.place_order(
        "main",
        PlaceOrderRequest(
            symbol=SYMBOL,
            side=side,
            type="LIMIT",
            quantity=qty,
            price=price,
            time_in_force="GTC",
            reduce_only=side == Side.SELL and pos_side == PosSide.BOTH,
            position_side=pos_side,
            new_client_order_id=coid,
            new_order_resp_type="RESULT",
        ),
    )
    return coid


async def _rest_master_stop(client: Any, pos_side: PosSide, qty: D, ref_price: D, tag: str) -> str:
    rows = await client.position_risk("main", SYMBOL)
    mark = next((r.mark_price for r in rows if r.mark_price > 0), ref_price)
    offset = max(D("1200"), (mark * D("0.02")).quantize(D("0.1")))
    stop_level = (ref_price - offset).quantize(D("0.1"))
    coid = f"{tag}-mstop-{time.time_ns()}"[:36]
    await client.place_order(
        "main",
        PlaceOrderRequest(
            symbol=SYMBOL,
            side=Side.SELL,
            type="STOP_MARKET",
            quantity=qty,
            stop_price=stop_level,
            reduce_only=pos_side == PosSide.BOTH,
            position_side=pos_side,
            working_type="MARK_PRICE",
            new_client_order_id=coid,
        ),
    )
    return coid


async def _ensure_master_stop(
    client: Any, pos_side: PosSide, qty: D, ref_price: D, tag: str
) -> str:
    for order in await client.open_orders("main", SYMBOL):
        if order.type == "STOP_MARKET":
            return order.client_order_id
    return await _rest_master_stop(client, pos_side, qty, ref_price, tag)


async def _cancel_coid(client: Any, account_id: str, coid: str) -> None:
    with contextlib.suppress(Exception):
        await client.cancel_order(account_id, SYMBOL, orig_client_order_id=coid)


async def _cancel_master_stops(client: Any) -> None:
    for order in await client.open_orders("main", SYMBOL):
        if order.type == "STOP_MARKET":
            await _cancel_coid(client, "main", order.client_order_id)


async def _master_limit_pending(client: Any) -> list[Any]:
    return [o for o in await client.open_orders("main", SYMBOL) if o.type == "LIMIT"]


async def _market_order(client: Any, side: Side, pos_side: PosSide, qty: D, tag: str) -> None:
    if qty == 0:
        return
    await client.place_order(
        "main",
        PlaceOrderRequest(
            symbol=SYMBOL,
            side=side,
            type="MARKET",
            quantity=qty,
            reduce_only=side == Side.SELL and pos_side == PosSide.BOTH,
            position_side=pos_side,
            new_client_order_id=f"{tag}-{time.time_ns()}"[:36],
            new_order_resp_type="RESULT",
        ),
    )


def _projector_symbol_qty(app: App) -> D:
    return sum(
        (p.qty for k, p in app.projector.state.positions.items() if k.symbol == SYMBOL), D("0")
    )


async def _copy_trade_count(app: App, status: str | None = None) -> int:
    if status is None:
        rows = await app.db.fetchall("SELECT trade_id FROM copy_trades WHERE symbol = ?", (SYMBOL,))
    else:
        rows = await app.db.fetchall(
            "SELECT trade_id FROM copy_trades WHERE symbol = ? AND status = ?", (SYMBOL, status)
        )
    return len(rows)


async def _wait_followers_settled(
    app: App, followers: list[str], polls: int = 3, interval: float = 2.0, timeout: float = 60.0
) -> None:
    deadline, last, stable = time.monotonic() + timeout, None, 0
    while time.monotonic() < deadline:
        current = [
            (
                await _lm.symbol_qty(app.master_client, aid),
                len(await _lm.follower_stops(app.master_client, aid)),
            )
            for aid in followers
        ]
        if all(q != 0 and st == 1 for q, st in current) and last is not None and current == last:
            stable += 1
            if stable >= polls - 1:
                return
        else:
            stable = 0
        last = list(current)
        await asyncio.sleep(interval)
    raise TimeoutError("timed out waiting for followers settled (stable qty + one stop)")


async def test_limit_entry_partials_track_filled_only(tmp_path: Path) -> None:
    async with _limit_session(tmp_path, "limit_c1", max_followers=2) as s:
        app, client, followers = s.app, s.app.master_client, s.followers
        position_side = await _lm.position_side(client)
        mark, tick = await _mark_price(client), await _tick_size(client)

        away = _snap_down(mark * D("0.97"), tick)
        away_coid = await _place_limit(
            client, Side.BUY, QTY_TOTAL, away, position_side, "pm-c1-away"
        )
        await _ensure_master_stop(client, position_side, QTY_TOTAL, away, "pm-c1a")

        async def _resting_not_mirrored() -> tuple[bool, str]:
            failures = []
            if await _lm.symbol_qty(client, "main") != 0:
                failures.append("master resting LIMIT filled immediately")
            if not any(o.client_order_id == away_coid for o in await _master_limit_pending(client)):
                failures.append("resting LIMIT missing from REST (pending intent not real)")
            if not any(o.type == "STOP_MARKET" for o in await client.open_orders("main", SYMBOL)):
                failures.append("no protective master STOP rests alongside the LIMIT entry")
            for aid in followers:
                if await _lm.symbol_qty(client, aid) != 0:
                    failures.append(f"{aid} mirrors pending intent")
            if await _copy_trade_count(app) != 0:
                failures.append("episode opened for unfilled LIMIT")
            if _projector_symbol_qty(app) != 0:
                failures.append(
                    f"projector nonzero while master flat: {_projector_symbol_qty(app)}"
                )
            return (not failures, "; ".join(failures))

        await _lm.wait_stable(
            _resting_not_mirrored, timeout=60.0, what="L1 resting LIMIT not mirrored"
        )
        await _cancel_coid(client, "main", away_coid)

        trajectory: list[D] = []
        partial_observations = 0
        filled = await _lm.symbol_qty(client, "main")
        assert filled == 0, f"away LIMIT filled before the walk: {filled}"
        for mi, mult in enumerate((D("0.999"), D("1.001"), D("1.003"), D("1.006"), D("1.010"))):
            filled = await _lm.symbol_qty(client, "main")
            remaining = QTY_TOTAL - filled
            if remaining < D("0.001"):
                break
            px = _snap_up(mark * mult, tick)
            coid = await _place_limit(
                client, Side.BUY, remaining, px, position_side, f"pm-c1-w{mi}"
            )
            await _ensure_master_stop(client, position_side, QTY_TOTAL, px, f"pm-c1-w{mi}")
            try:
                prev, deadline = filled, time.monotonic() + 25
                while time.monotonic() < deadline:
                    await asyncio.sleep(1.0)
                    cur = await _lm.symbol_qty(client, "main")
                    if cur != prev:
                        trajectory.append(cur)
                        if D("0") < cur < QTY_TOTAL:
                            partial_observations += 1
                        prev = cur
                        if cur >= QTY_TOTAL:
                            break
            finally:
                await _cancel_coid(client, "main", coid)
            filled = await _lm.symbol_qty(client, "main")
            if filled >= QTY_TOTAL or (filled > 0 and partial_observations >= 2):
                break

        await _cancel_coid(client, "main", away_coid)
        for order in await _master_limit_pending(client):
            await _cancel_coid(client, "main", order.client_order_id)
        filled = await _lm.symbol_qty(client, "main")
        if filled == 0:
            pytest.skip(
                f"walk produced no fills (trajectory={trajectory}); "
                "market ran away from the limit steps"
            )
        branch = "full-fill" if filled >= QTY_TOTAL else f"{partial_observations}-partial"

        await _wait_followers_settled(app, followers)
        settled_followers = {aid: await _lm.symbol_qty(client, aid) for aid in followers}
        assert await _copy_trade_count(app, "OPEN") == 1, (
            f"L1 ({branch}): expected a single OPEN episode, trajectory={trajectory}"
        )

        async def _holds_filled_only() -> tuple[bool, str]:
            failures = []
            if (mqty := await _lm.symbol_qty(client, "main")) != filled:
                failures.append(f"master {mqty} != filled {filled}")
            if await _master_limit_pending(client):
                failures.append("pending LIMIT remainder still open")
            if _projector_symbol_qty(app) != filled:
                failures.append(f"projector {_projector_symbol_qty(app)} != filled {filled}")
            for aid in followers:
                cur = await _lm.symbol_qty(client, aid)
                if cur != settled_followers[aid]:
                    failures.append(
                        f"{aid} drifted {settled_followers[aid]} -> {cur} "
                        f"after pending cancelled (branch={branch})"
                    )
                if cur == 0:
                    failures.append(f"{aid} flat despite filled master {filled}")
            if await _copy_trade_count(app, "OPEN") != 1:
                failures.append("episode count != 1 after remainder cancelled")
            return (not failures, "; ".join(failures))

        await _lm.wait_stable(
            _holds_filled_only, timeout=60.0, what="L1 followers hold filled qty only"
        )
        await _cancel_master_stops(client)
        await _market_order(client, Side.SELL, position_side, filled, "pm-c1-close")


async def test_limit_reduction_partials_converge_to_residual(tmp_path: Path) -> None:
    async with _limit_session(tmp_path, "limit_c2", max_followers=2) as s:
        app, client, followers = s.app, s.app.master_client, s.followers
        position_side = await _lm.position_side(client)
        mark, tick = await _mark_price(client), await _tick_size(client)
        await _market_order(client, Side.BUY, position_side, QTY, "pm-c2-open")
        pos = next(p for p in await client.position_risk("main", SYMBOL) if p.position_amt != 0)
        await _rest_master_stop(client, position_side, QTY, pos.entry_price, "pm-c2-entry")
        await _wait_followers_settled(app, followers)
        entry_followers = {aid: await _lm.symbol_qty(client, aid) for aid in followers}
        assert await _copy_trade_count(app, "OPEN") == 1

        away = _snap_up(mark * D("1.03"), tick)
        reduce_coid = await _place_limit(client, Side.SELL, QTY, away, position_side, "pm-c2-red")

        async def _reduction_not_frontrun() -> tuple[bool, str]:
            failures = []
            if await _lm.symbol_qty(client, "main") != QTY:
                failures.append("master moved before the reduction filled")
            if not any(
                o.client_order_id == reduce_coid for o in await _master_limit_pending(client)
            ):
                failures.append("pending reduction missing from REST")
            for aid in followers:
                if (cur := await _lm.symbol_qty(client, aid)) != entry_followers[aid]:
                    failures.append(f"{aid} front-ran pending reduction to {cur}")
            return (not failures, "; ".join(failures))

        await _lm.wait_stable(
            _reduction_not_frontrun, timeout=60.0, what="L2 pending reduction not front-run"
        )
        await _cancel_coid(client, "main", reduce_coid)

        residual = await _lm.symbol_qty(client, "main")
        assert residual == QTY
        for mi, mult in enumerate((D("1.001"), D("0.999"), D("0.997"), D("0.995"))):
            residual = await _lm.symbol_qty(client, "main")
            if residual < QTY:
                break
            px = _snap_down(mark * mult, tick)
            coid = await _place_limit(
                client, Side.SELL, residual, px, position_side, f"pm-c2-w{mi}"
            )
            try:
                deadline = time.monotonic() + 25
                while time.monotonic() < deadline:
                    await asyncio.sleep(1.0)
                    if await _lm.symbol_qty(client, "main") < residual:
                        break
            finally:
                await _cancel_coid(client, "main", coid)
        for order in await _master_limit_pending(client):
            await _cancel_coid(client, "main", order.client_order_id)
        residual = await _lm.symbol_qty(client, "main")
        if residual == QTY:
            pytest.skip("reduction walk produced no fills; market ran away from the limit steps")
        if residual == 0:
            pytest.skip(
                f"reduction filled in full ({QTY}); residual-convergence row needs a partial"
            )

        async def _converged_to_residual() -> tuple[bool, str]:
            failures = []
            if await _lm.symbol_qty(client, "main") != residual:
                failures.append("master moved after remainder cancelled")
            if _projector_symbol_qty(app) != residual:
                failures.append(
                    f"projector {_projector_symbol_qty(app)} != REST residual {residual}"
                )
            for aid in followers:
                cur = await _lm.symbol_qty(client, aid)
                if cur == 0:
                    failures.append(f"{aid} flat despite residual {residual}")
                elif cur >= entry_followers[aid]:
                    failures.append(f"{aid} did not reduce: {entry_followers[aid]} -> {cur}")
            return (not failures, "; ".join(failures))

        await _lm.wait_stable(
            _converged_to_residual, timeout=60.0, what="L2 followers converged to residual"
        )
        await _cancel_master_stops(client)
        await _market_order(client, Side.SELL, position_side, residual, "pm-c2-close")


async def test_limit_flat_single_episode_no_duplicates(tmp_path: Path) -> None:
    async with _limit_session(tmp_path, "limit_c3", max_followers=2) as s:
        app, client, audit, followers = s.app, s.app.master_client, s.audit, s.followers
        position_side = await _lm.position_side(client)
        await _market_order(client, Side.BUY, position_side, QTY, "pm-c3-open")
        pos = next(p for p in await client.position_risk("main", SYMBOL) if p.position_amt != 0)
        await _rest_master_stop(client, position_side, QTY, pos.entry_price, "pm-c3-entry")
        await _wait_followers_settled(app, followers)
        assert await _copy_trade_count(app, "OPEN") == 1

        await _cancel_master_stops(client)
        await _market_order(client, Side.SELL, position_side, QTY, "pm-c3-close")

        async def _all_flat() -> tuple[bool, str]:
            failures = [
                f"{aid} not flat" for aid in s.accounts if await _lm.symbol_qty(client, aid) != 0
            ]
            return (not failures, "; ".join(failures))

        await _lm.wait_stable(_all_flat, timeout=60.0, what="L3 all accounts flat")
        await _lm.assert_flat(audit, s.accounts)

        total = await _copy_trade_count(app)
        open_count = await _copy_trade_count(app, "OPEN")
        assert total == 1, f"expected exactly one episode, found {total}"
        assert open_count == 0, f"expected no OPEN episode after close, found {open_count}"
        rows = await app.db.fetchall("SELECT status FROM copy_trades WHERE symbol = ?", (SYMBOL,))
        assert len(rows) == 1 and rows[0]["status"] != "OPEN"
        link_rows = await app.db.fetchall("SELECT follower_client_order_id FROM order_links", ())
        coids = [str(row["follower_client_order_id"]) for row in link_rows]
        assert len(coids) == len(set(coids)), f"duplicate follower order links: {coids}"
