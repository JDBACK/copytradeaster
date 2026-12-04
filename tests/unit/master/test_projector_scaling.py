"""Regression tests for S2 MasterProjector lock release and state snapshot isolation."""

from __future__ import annotations

import asyncio
from decimal import Decimal as D

from copytradeaster.domain.models import PositionKey, PosSide
from copytradeaster.master.projector import MasterDelta, MasterProjector
from copytradeaster.storage.database import Database
from copytradeaster.storage.repositories import (
    CopyTradeRepo,
    MasterEventRepo,
    OrderLinkRepo,
    SettingsRepo,
)


def _order_trade(qty: str, *, event_time: int, order_id: int) -> dict:
    return {
        "e": "ORDER_TRADE_UPDATE",
        "E": event_time,
        "o": {
            "s": "BTCUSDT",
            "c": f"master-{order_id}",
            "S": "BUY",
            "o": "MARKET",
            "X": "FILLED",
            "x": "TRADE",
            "i": order_id,
            "l": qty,
            "z": qty,
            "L": "65000",
            "ap": "65000",
            "ps": "BOTH",
            "R": False,
            "cp": False,
            "wt": "MARK_PRICE",
            "T": event_time,
            "t": order_id * 10,
        },
    }


async def test_apply_raw_releases_state_lock_before_on_delta_and_isolates_snapshot(db: Database):
    entered, release = asyncio.Event(), asyncio.Event()
    emitted: list[MasterDelta] = []
    lock_held: list[bool] = []

    async def on_delta(delta: MasterDelta) -> None:
        emitted.append(delta)
        lock_held.append(proj._state_lock.locked())
        if len(emitted) == 1:
            entered.set()
            await release.wait()

    proj = MasterProjector(
        MasterEventRepo(db), CopyTradeRepo(db), OrderLinkRepo(db), SettingsRepo(db), on_delta
    )
    first = asyncio.create_task(proj.apply_raw(_order_trade("0.5", event_time=1001, order_id=1)))
    await asyncio.wait_for(entered.wait(), timeout=2)
    assert lock_held == [False]
    await asyncio.wait_for(
        proj.apply_raw(_order_trade("0.75", event_time=1002, order_id=2)), timeout=2
    )
    release.set()
    await first

    key = PositionKey("BTCUSDT", PosSide.BOTH)
    assert emitted[0].state.positions[key].qty == D("0.5")
    assert emitted[1].state.positions[key].qty == D("1.25")
    assert proj.state.positions[key].qty == D("1.25")
