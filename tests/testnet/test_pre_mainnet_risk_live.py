"""Package D: pre-mainnet RISK live matrix (PM-B5/B6/B7, REAL testnet only)."""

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
from copytradeaster.domain.models import PosSide, RiskPolicy, Side
from copytradeaster.storage.repositories import SettingsRepo
from tests.testnet import test_engine_corrective_live as corrective_live
from tests.testnet.support import live_matrix as _lm

corrective_campaign = corrective_live.campaign

pytestmark = [
    pytest.mark.testnet,
    pytest.mark.skipif(
        os.environ.get("CT_TESTNET") != "1", reason="signed testnet runs require CT_TESTNET=1"
    ),
]

SYMBOL, MASTER_QTY, NEAR_STOP_DISTANCE = _lm.SYMBOL, D("0.004"), D("1200")


@asynccontextmanager
async def _risk_session(
    tmp_path: Path, name: str, risk: D = D("0.01"), max_leverage: int = 20
) -> AsyncIterator[tuple[App, Any, str]]:
    async with _lm.live_matrix_session(tmp_path, name, max_followers=1) as s:
        app, client, follower = s.app, s.app.master_client, s.followers[0]
        for aid in s.accounts:
            await _lm.flatten_account(client, aid)
        await SettingsRepo(app.db).upsert_policy(
            RiskPolicy(
                risk_percent=risk, max_leverage=max_leverage, max_entry_deviation_pct=D("0.01")
            ),
            follower,
        )
        await _lm.wait_for(lambda: _lm.ready_flag(app), 90, "READY after pre-flatten")
        yield app, client, follower


async def _available_usdt(client: Any, account_id: str) -> D:
    for bal in await client.balance(account_id):
        if bal.asset == "USDT":
            return bal.available_balance
    return D("0")


async def _open_master(
    client: Any,
    pos_side: PosSide,
    tag: str,
    *,
    short: bool = False,
    qty: D = MASTER_QTY,
    stop_distance: D = NEAR_STOP_DISTANCE,
) -> dict[str, Any]:
    leg = (PosSide.SHORT if pos_side != PosSide.BOTH else PosSide.BOTH) if short else pos_side
    stamp = time.time_ns()
    es, ss = (Side.SELL, Side.BUY) if short else (Side.BUY, Side.SELL)
    await client.place_order(
        "main",
        PlaceOrderRequest(
            symbol=SYMBOL,
            side=es,
            type="MARKET",
            quantity=qty,
            position_side=leg,
            new_client_order_id=f"{tag}-open-{stamp}"[:36],
            new_order_resp_type="RESULT",
        ),
    )
    pos = next(p for p in await client.position_risk("main", SYMBOL) if p.position_amt != 0)
    stop_level = (pos.entry_price + (stop_distance if short else -stop_distance)).quantize(D("0.1"))
    stop = await client.place_order(
        "main",
        PlaceOrderRequest(
            symbol=SYMBOL,
            side=ss,
            type="STOP_MARKET",
            quantity=abs(pos.position_amt),
            stop_price=stop_level,
            reduce_only=leg == PosSide.BOTH,
            position_side=leg,
            working_type="MARK_PRICE",
            new_client_order_id=f"{tag}-stop-{stamp}"[:36],
        ),
    )
    return {
        "position_side": leg,
        "stop_coid": stop.client_order_id,
        "stop_price": stop_level,
        "entry_price": pos.entry_price,
    }


async def _move_master_stop(client: Any, opened: dict[str, Any], tag: str, new_stop: D) -> str:
    pos_side = opened["position_side"]
    with contextlib.suppress(Exception):
        await client.cancel_order("main", SYMBOL, orig_client_order_id=opened["stop_coid"])
    mpos = next(
        p
        for p in await client.position_risk("main", SYMBOL)
        if p.position_amt != 0 and p.position_side == pos_side
    )
    rep = await client.place_order(
        "main",
        PlaceOrderRequest(
            symbol=SYMBOL,
            side=Side.SELL if mpos.position_amt > 0 else Side.BUY,
            type="STOP_MARKET",
            quantity=abs(mpos.position_amt),
            stop_price=new_stop.quantize(D("0.1")),
            reduce_only=pos_side == PosSide.BOTH,
            position_side=pos_side,
            working_type="MARK_PRICE",
            new_client_order_id=f"{tag}-mvstop-{time.time_ns()}"[:36],
        ),
    )
    return rep.client_order_id


async def _master_close(client: Any, pos_side: PosSide, tag: str, qty: D | None = None) -> None:
    mpos = next(
        (
            p
            for p in await client.position_risk("main", SYMBOL)
            if p.symbol == SYMBOL and p.position_side == pos_side and p.position_amt != 0
        ),
        None,
    )
    if mpos is None:
        return
    use_qty = abs(mpos.position_amt) if qty is None else qty
    if use_qty == 0:
        return
    await client.place_order(
        "main",
        PlaceOrderRequest(
            symbol=SYMBOL,
            side=Side.SELL if mpos.position_amt > 0 else Side.BUY,
            type="MARKET",
            quantity=use_qty,
            reduce_only=pos_side == PosSide.BOTH,
            position_side=pos_side,
            new_client_order_id=f"{tag}-close-{time.time_ns()}"[:36],
            new_order_resp_type="RESULT",
        ),
    )


async def _teardown_master(client: Any, stop_coids: list[str]) -> None:
    for coid in stop_coids:
        with contextlib.suppress(Exception):
            await client.cancel_order("main", SYMBOL, orig_client_order_id=coid)
    seen: set[PosSide] = set()
    for pos in await client.position_risk("main", SYMBOL):
        if pos.symbol == SYMBOL and pos.position_amt != 0 and pos.position_side not in seen:
            seen.add(pos.position_side)
            with contextlib.suppress(Exception):
                await _master_close(client, pos.position_side, "pm-end")


async def _wait_follower_protected(client: Any, follower: str, timeout: float = 180.0) -> None:
    async def protected() -> bool:
        return (
            await _lm.symbol_qty(client, follower) != 0
            and len(await _lm.follower_stops(client, follower)) >= 1
        )

    await _lm.wait_for(protected, timeout, f"follower {follower} protected from real WS event")


async def test_dust1_proportional_dust_stays_flat_until_episode_end(tmp_path: Path) -> None:
    async with _risk_session(tmp_path, "risk_dust1", D("0.01"), 20) as (_app, client, follower):
        pos_side = await _lm.position_side(client)
        opened = await _open_master(client, pos_side, "pm-d1", qty=D("0.008"))
        await _wait_follower_protected(client, follower)

        follower_before = abs(await _lm.symbol_qty(client, follower))
        master_before = abs(await _lm.symbol_qty(client, "main"))
        assert follower_before > 0 and master_before > 0
        leave = D("0.001")
        if follower_before * leave / master_before >= D("0.001"):
            pytest.skip(
                f"copy ratio too large for a dust leg: "
                f"follower={follower_before} master={master_before}"
            )
        await _master_close(client, pos_side, "pm-d1-p", master_before - leave)

        async def dust_flat() -> bool:
            return await _lm.symbol_qty(client, follower) == 0

        await _lm.wait_for(dust_flat, 120, "follower dust-flattened by proportional reduction")
        await asyncio.sleep(25)
        assert await _lm.symbol_qty(client, follower) == 0, "dust leg re-opened inside its episode"
        assert abs(await _lm.symbol_qty(client, "main")) > 0, (
            "master episode ended before the stickiness check"
        )
        await _teardown_master(client, [opened["stop_coid"]])


async def test_dust2_riskcap_zero_reenters_same_episode(tmp_path: Path) -> None:
    async with _risk_session(tmp_path, "risk_dust2", D("0.002"), 3) as (_app, client, follower):
        budget = (await _available_usdt(client, follower)) * D("0.002")
        if budget < D("1.2"):
            pytest.skip(f"follower budget {budget} USDT too small for a shaped entry")
        pos_side = await _lm.position_side(client)
        opened = await _open_master(client, pos_side, "pm-d2")
        await _wait_follower_protected(client, follower)

        entry = opened["entry_price"]
        zero_bound = budget / D("0.001")
        floor = (zero_bound * D("1.1")).quantize(D("0.1"))
        ceiling = (entry * D("0.15")).quantize(D("0.1"))
        if floor > ceiling:
            pytest.skip(
                f"no cap-zero window: zero_bound={zero_bound} entry={entry} budget={budget}"
            )
        opened["stop_coid"] = await _move_master_stop(client, opened, "pm-d2", entry - ceiling)

        async def cap_flat() -> bool:
            return await _lm.symbol_qty(client, follower) == 0

        await _lm.wait_for(cap_flat, 120, "follower flattened by transient risk-cap zero")
        opened["stop_coid"] = await _move_master_stop(
            client, opened, "pm-d2", entry - NEAR_STOP_DISTANCE
        )
        await _wait_follower_protected(client, follower)
        assert abs(await _lm.symbol_qty(client, follower)) > 0
        await _teardown_master(client, [opened["stop_coid"]])


async def test_dust3_flip_close_reopens_reversed_leg(tmp_path: Path) -> None:
    async with _risk_session(tmp_path, "risk_dust3", D("0.01"), 20) as (_app, client, follower):
        pos_side = await _lm.position_side(client)
        opened = await _open_master(client, pos_side, "pm-d3")
        await _wait_follower_protected(client, follower)
        assert await _lm.symbol_qty(client, follower) > 0

        await client.cancel_order("main", SYMBOL, orig_client_order_id=opened["stop_coid"])
        if await _lm.symbol_qty(client, "main") == 0:
            pytest.skip("master stop triggered before the flip: market event voids the scenario")
        await _master_close(client, pos_side, "pm-d3")
        flipped = await _open_master(client, pos_side, "pm-d3", short=True)

        async def follower_short_protected() -> bool:
            if pos_side == PosSide.BOTH:
                if await _lm.symbol_qty(client, follower) >= 0:
                    return False
            else:
                if await _lm.leg_qty(client, follower, PosSide.SHORT) == 0:
                    return False
            return len(await _lm.follower_stops(client, follower)) >= 1

        await _lm.wait_for(follower_short_protected, 180, "follower reversed into protected short")
        await _teardown_master(client, [opened["stop_coid"], flipped["stop_coid"]])


async def test_protection_cancel_restores_follower_stop(tmp_path: Path) -> None:
    async with _risk_session(tmp_path, "risk_prot1", D("0.01"), 20) as (_app, client, follower):
        pos_side = await _lm.position_side(client)
        opened = await _open_master(client, pos_side, "pm-p1")
        await _wait_follower_protected(client, follower)

        for stop in await _lm.follower_stops(client, follower):
            await client.cancel_order(follower, SYMBOL, orig_client_order_id=stop.client_order_id)
        opened["stop_coid"] = await _move_master_stop(client, opened, "pm-p1", opened["stop_price"])

        async def stop_restored() -> bool:
            return (
                await _lm.symbol_qty(client, follower) != 0
                and len(await _lm.follower_stops(client, follower)) == 1
            )

        await _lm.wait_for(stop_restored, 180, "follower Stop restored after external cancel")
        await _teardown_master(client, [opened["stop_coid"]])


async def test_protection_naked_leg_safety_flattened(tmp_path: Path) -> None:
    async with _risk_session(tmp_path, "risk_prot2", D("0.01"), 20) as (_app, client, follower):
        pos_side = await _lm.position_side(client)
        opened = await _open_master(client, pos_side, "pm-p2")
        await _wait_follower_protected(client, follower)
        assert abs(await _lm.symbol_qty(client, follower)) > 0

        with contextlib.suppress(Exception):
            await client.cancel_order("main", SYMBOL, orig_client_order_id=opened["stop_coid"])
        for stop in await _lm.follower_stops(client, follower):
            with contextlib.suppress(Exception):
                await client.cancel_order(
                    follower, SYMBOL, orig_client_order_id=stop.client_order_id
                )
        master_before = abs(await _lm.symbol_qty(client, "main"))
        await _master_close(client, pos_side, "pm-p2-p", master_before / 2)

        async def naked_flat() -> bool:
            return (
                await _lm.symbol_qty(client, follower) == 0
                and await client.open_orders(follower, SYMBOL) == []
            )

        await _lm.wait_for(naked_flat, 180, "naked follower leg safety-flattened")
        await _teardown_master(client, [opened["stop_coid"]])


async def test_liquidation_invariant_holds_safe_leg_live(corrective_campaign: Any) -> None:
    c = corrective_campaign
    await c.open_master("BTCUSDT", PosSide.LONG, D("0.03"))
    await c.converge()
    actual = await c.snapshot()
    legs = [p for p in actual.positions.values() if p.qty]
    assert len(legs) == 1 and legs[0].stop is not None
    leg = legs[0]
    liq, mark, stop = leg.liquidation_price, leg.mark_price, leg.stop.stop_price
    violated = D(0) < liq <= mark and liq >= stop * D("0.995")
    assert c.app.coordinator._liquidation_violated(leg, stop) == violated
    assert not violated, (
        f"entry survived with unsafe signed geometry: liq={liq}, mark={mark}, stop={stop}"
    )
    await c.app.leverage._maintain_once()
    await c.converge()
    held = (await c.snapshot()).positions[leg.key]
    assert held.qty != 0 and held.stop is not None
    c.evidence["safe_leg"] = {
        "entry": leg.entry_price,
        "mark": mark,
        "liquidation": liq,
        "stop": stop,
        "held_qty": held.qty,
    }
