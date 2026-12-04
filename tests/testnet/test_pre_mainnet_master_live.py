"""Package B: Snapshot / WS / Startup live matrix (pre-mainnet, REAL testnet only)."""

from __future__ import annotations

import asyncio
import contextlib
import os
import time
from collections.abc import AsyncIterator, Iterator
from contextlib import asynccontextmanager, contextmanager
from decimal import Decimal as D
from pathlib import Path
from typing import Any

import httpx
import pytest

from copytradeaster.app import App
from copytradeaster.aster.trading_api import PlaceOrderRequest
from copytradeaster.domain.models import Side
from tests.testnet.support import live_matrix as _lm

pytestmark = [
    pytest.mark.testnet,
    pytest.mark.skipif(
        os.environ.get("CT_TESTNET") != "1", reason="signed testnet runs require CT_TESTNET=1"
    ),
]

SYMBOL, QTY = _lm.SYMBOL, _lm.QTY


@asynccontextmanager
async def _master_session(
    tmp_path: Path, name: str, *, max_followers: int = 2
) -> AsyncIterator[_lm.LiveMatrixSession]:
    async with _lm.live_matrix_session(tmp_path, name, max_followers=max_followers) as s:
        for account_id in s.accounts:
            await _lm.flatten_account(s.app.master_client, account_id)
        await _lm.wait_for(lambda: _lm.ready_flag(s.app), 90, "READY after pre-flatten")
        yield s


@contextmanager
def _capture_trades(app: App) -> Iterator[list[dict[str, Any]]]:
    seen: list[dict[str, Any]] = []
    original = app._enqueue

    def _tap(raw: dict[str, Any], *, received_at: float | None = None) -> Any:
        if isinstance(raw, dict) and raw.get("e") == "ORDER_TRADE_UPDATE":
            order = raw.get("o", {})
            if isinstance(order, dict) and order.get("s") == SYMBOL and order.get("x") == "TRADE":
                seen.append(dict(raw))
        return original(raw, received_at=received_at)

    app._enqueue = _tap
    try:
        yield seen
    finally:
        app._enqueue = original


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


def _projector_symbol_qty(app: App) -> D:
    return sum(
        (pos.qty for key, pos in app.projector.state.positions.items() if key.symbol == SYMBOL),
        D("0"),
    )


async def _copy_trade_count(app: App, status: str | None = None) -> int:
    if status is None:
        rows = await app.db.fetchall("SELECT trade_id FROM copy_trades WHERE symbol = ?", (SYMBOL,))
    else:
        rows = await app.db.fetchall(
            "SELECT trade_id FROM copy_trades WHERE symbol = ? AND status = ?", (SYMBOL, status)
        )
    return len(rows)


async def test_rebuild_holds_queued_trade_no_double_apply(tmp_path: Path) -> None:
    async with _master_session(tmp_path, "master_b1", max_followers=2) as s:
        app, client, followers = s.app, s.app.master_client, s.followers
        with _capture_trades(app) as seen:
            gen_before = app.projector.generation
            position_side = await _lm.position_side(client)
            boundary = asyncio.create_task(app._establish_master_boundary("pre-mainnet-b1-hold"))
            await asyncio.sleep(1.0)
            opened = await _lm.open_master_long(client, position_side, "pm-b1")
            await boundary

        await _lm.wait_followers_protected(app, followers)
        await _lm.wait_for(lambda: _lm.ready_flag(app), 120, "READY after held-trade boundary")
        assert seen, "no real WS TRADE frame observed for the master fill"
        assert app.projector.generation > gen_before
        assert await _copy_trade_count(app, "OPEN") == 1
        for aid in followers:
            assert await _lm.symbol_qty(client, aid) != 0
            assert len(await _lm.follower_stops(client, aid)) == 1
        with contextlib.suppress(Exception):
            await client.cancel_order("main", SYMBOL, orig_client_order_id=opened["stop_coid"])
        await _lm.close_master_long(client, position_side, "pm-b1")


async def test_delayed_stale_trade_post_snapshot_no_mutation(tmp_path: Path) -> None:
    async with _master_session(tmp_path, "master_b2", max_followers=1) as s:
        app, client, followers = s.app, s.app.master_client, s.followers
        with _capture_trades(app) as seen:
            position_side = await _lm.position_side(client)
            opened = await _lm.open_master_long(client, position_side, "pm-b2")

            async def _captured() -> bool:
                return len(seen) > 0

            await _lm.wait_for(_captured, 60, "real WS TRADE frame")

        await _lm.wait_followers_protected(app, followers)
        await _wait_followers_settled(app, followers)
        follower = followers[0]
        qty_before = await _lm.symbol_qty(client, follower)
        stops_before = len(await _lm.follower_stops(client, follower))
        trades_before = await _copy_trade_count(app)

        raw = seen[0]
        order, event_time = raw["o"], int(raw.get("E", 0))
        assert event_time > 0, "real TRADE frame carries no exchange timestamp"
        dedup_key = (
            f"ORDER_TRADE_UPDATE:{event_time}:{order.get('i')}:{order.get('x')}:{order.get('t')}"
        )
        await app.db.execute_write("DELETE FROM master_events WHERE dedup_key = ?", (dedup_key,))
        await app.projector.rebuild_full(client, "main")
        assert event_time <= app.projector._authoritative_cutoff_ms
        await app.projector.apply_raw(dict(raw), generation=app.projector.generation)

        async def _s2_no_mutation() -> tuple[bool, str]:
            failures = []
            proj_qty, rest_qty = _projector_symbol_qty(app), await _lm.symbol_qty(client, "main")
            if proj_qty != rest_qty:
                failures.append(f"projector {proj_qty} != REST {rest_qty}")
            if (count := await _copy_trade_count(app)) != trades_before:
                failures.append(f"copy_trades {count} != {trades_before}")
            if (fqty := await _lm.symbol_qty(client, follower)) != qty_before:
                failures.append(f"follower {follower} {fqty} != {qty_before}")
            if (fstops := len(await _lm.follower_stops(client, follower))) != stops_before:
                failures.append(f"stops {fstops} != {stops_before}")
            if not await _lm.ready_flag(app):
                failures.append("ready flag != true")
            return (not failures, "; ".join(failures))

        await _lm.wait_stable(_s2_no_mutation, timeout=60.0, what="S2 no-mutation")
        with contextlib.suppress(Exception):
            await client.cancel_order("main", SYMBOL, orig_client_order_id=opened["stop_coid"])
        await _lm.close_master_long(client, position_side, "pm-b2")


async def test_reconnect_gap_fill_converges_no_duplicates(tmp_path: Path) -> None:
    async with _master_session(tmp_path, "master_b3", max_followers=2) as s:
        app, client, followers = s.app, s.app.master_client, s.followers
        reconnects_before = app._stream_reconnect_count
        await client.close_listen_key("main")

        async def _reconnected() -> bool:
            return app._stream_reconnect_count > reconnects_before

        await _lm.wait_for(_reconnected, 90, "master user stream reconnect")
        position_side = await _lm.position_side(client)
        opened = await _lm.open_master_long(client, position_side, "pm-b3")
        await _lm.wait_followers_protected(app, followers)
        await _lm.wait_for(lambda: _lm.ready_flag(app), 120, "READY after reconnect boundary")

        async def _w1_converged() -> tuple[bool, str]:
            failures = []
            if (open_count := await _copy_trade_count(app, "OPEN")) != 1:
                failures.append(f"OPEN episodes {open_count} != 1")
            proj_qty, rest_qty = _projector_symbol_qty(app), await _lm.symbol_qty(client, "main")
            if proj_qty != rest_qty:
                failures.append(f"projector {proj_qty} != REST {rest_qty}")
            for aid in followers:
                if await _lm.symbol_qty(client, aid) == 0:
                    failures.append(f"{aid} flat")
                if (fstops := len(await _lm.follower_stops(client, aid))) != 1:
                    failures.append(f"{aid} stops {fstops} != 1")
            return (not failures, "; ".join(failures))

        await _lm.wait_stable(_w1_converged, timeout=60.0, what="W1 convergence")
        with contextlib.suppress(Exception):
            await client.cancel_order("main", SYMBOL, orig_client_order_id=opened["stop_coid"])
        await _lm.close_master_long(client, position_side, "pm-b3")


async def test_failed_resnapshot_closes_admission_then_recovers_to_rest(tmp_path: Path) -> None:
    async with _master_session(tmp_path, "master_b4", max_followers=2) as s:
        app, client, followers = s.app, s.app.master_client, s.followers
        position_side = await _lm.position_side(client)
        opened = await _lm.open_master_long(client, position_side, "pm-b4")
        await _lm.wait_followers_protected(app, followers)

        original_balance, calls = client.balance, 0

        async def _flaky_balance(account_id: str) -> Any:
            nonlocal calls
            calls += 1
            if calls == 1:
                raise RuntimeError("injected-resnapshot-failure")
            return await original_balance(account_id)

        client.balance = _flaky_balance
        try:
            with pytest.raises(RuntimeError, match="injected-resnapshot-failure"):
                await app._establish_master_boundary("pre-mainnet-b4-injected")
        finally:
            client.balance = original_balance
        assert calls == 1
        assert not app.ready
        assert await app.settings.get_flag("ready") == "false"
        assert not app._master_entry_admitted()

        assert await app._establish_master_boundary("pre-mainnet-b4-recovery")
        await _lm.wait_for(lambda: _lm.ready_flag(app), 120, "READY after recovery boundary")

        async def _w2_matches_rest() -> tuple[bool, str]:
            failures = []
            proj_qty, rest_qty = _projector_symbol_qty(app), await _lm.symbol_qty(client, "main")
            if not (proj_qty == rest_qty != 0):
                failures.append(f"projector {proj_qty} vs REST {rest_qty} (expected equal nonzero)")
            rest_stops = [
                o for o in await client.open_orders("main", SYMBOL) if o.type == "STOP_MARKET"
            ]
            if len(rest_stops) != 1:
                failures.append(f"REST stops {len(rest_stops)} != 1")
            nz = [
                k
                for k, p in app.projector.state.positions.items()
                if k.symbol == SYMBOL and p.qty != 0
            ]
            if len(nz) != 1:
                failures.append(f"projector nonzero keys {len(nz)} != 1")
            elif len(rest_stops) == 1:
                pstop = app.projector.state.positions[nz[0]].stop
                if pstop is None:
                    failures.append("projector stop is None")
                elif pstop.stop_price != rest_stops[0].stop_price:
                    failures.append(f"stop {pstop.stop_price} != REST {rest_stops[0].stop_price}")
            for aid in followers:
                if await _lm.symbol_qty(client, aid) == 0:
                    failures.append(f"{aid} flat")
                if (fstops := len(await _lm.follower_stops(client, aid))) != 1:
                    failures.append(f"{aid} stops {fstops} != 1")
            return (not failures, "; ".join(failures))

        await _lm.wait_stable(_w2_matches_rest, timeout=60.0, what="W2 recovery-equals-REST")
        with contextlib.suppress(Exception):
            await client.cancel_order("main", SYMBOL, orig_client_order_id=opened["stop_coid"])
        await _lm.close_master_long(client, position_side, "pm-b4")


async def test_startup_transient_master_change_no_stale_follower_entry(tmp_path: Path) -> None:
    settings1, followers = await _lm.prepare_scratch(tmp_path, "master_b5a", max_followers=2)
    app1 = App(settings1)
    try:
        await app1.start()
        for aid in ["main", *followers]:
            await _lm.flatten_account(app1.master_client, aid)
        await _lm.wait_for(lambda: _lm.ready_flag(app1), 90, "READY after pre-flatten")
    finally:
        with contextlib.suppress(Exception):
            for aid in ["main", *followers]:
                await _lm.flatten_account(app1.master_client, aid)
        with contextlib.suppress(Exception):
            await app1.stop()

    settings2, followers2 = await _lm.prepare_scratch(tmp_path, "master_b5b", max_followers=2)
    assert followers2 == followers[: len(followers2)]
    app2, started = App(settings2), False
    audit_http2 = httpx.AsyncClient(timeout=httpx.Timeout(15.0))
    audit_client2 = None
    try:
        start_task = asyncio.create_task(app2.start())

        async def _snapshot_done_not_ready() -> bool:
            return app2.projector.generation >= 1 and not app2.ready

        await _lm.wait_for(_snapshot_done_not_ready, 120, "startup boundary window", interval=0.2)
        if app2.ready:
            pytest.skip("startup boundary reached READY before the transient fired")
        position_side = await _lm.position_side(app2.master_client)
        await app2.master_client.place_order(
            "main",
            PlaceOrderRequest(
                symbol=SYMBOL,
                side=Side.BUY,
                type="MARKET",
                quantity=QTY,
                position_side=position_side,
                new_client_order_id=f"pm-b5-open-{time.time_ns()}"[:36],
                new_order_resp_type="RESULT",
            ),
        )
        await asyncio.sleep(2.0)
        await _lm.close_master_long(app2.master_client, position_side, "pm-b5")
        await start_task
        started = True
        assert app2._ready
        audit_client2 = _lm.audit_client(app2, audit_http2)
        await _lm.wait_for(lambda: _lm.ready_flag(app2), 120, "READY after slow startup")
        assert await _copy_trade_count(app2) == 0
        assert len(await app2.db.fetchall("SELECT id FROM order_links", ())) == 0
        await _lm.assert_flat(audit_client2, ["main", *followers2])
    finally:
        if started:
            audit = audit_client2 if audit_client2 is not None else app2.master_client
            await _lm.flatten_audit_stop(app2, audit, audit_http2, ["main", *followers2])
        else:
            with contextlib.suppress(Exception):
                await app2.stop()
            with contextlib.suppress(Exception):
                await audit_http2.aclose()
