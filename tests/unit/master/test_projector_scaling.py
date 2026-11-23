"""Regression tests for S2 MasterProjector lock release and state snapshot isolation."""

from __future__ import annotations

import asyncio
from decimal import Decimal as D
from pathlib import Path

import pytest

from copytradeaster.domain.models import PositionKey, PosSide
from copytradeaster.master.projector import MasterDelta, MasterProjector
from copytradeaster.storage.database import Database
from copytradeaster.storage.repositories import (
    CopyTradeRepo,
    MasterEventRepo,
    OrderLinkRepo,
    SettingsRepo,
)


@pytest.fixture
async def db(tmp_path: Path):
    d = Database(tmp_path / "proj_s2.sqlite3")
    await d.connect()
    await d.migrate()
    yield d
    await d.close()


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
    delta_entered = asyncio.Event()
    release_delta = asyncio.Event()
    emitted: list[MasterDelta] = []
    lock_held_during_callback: list[bool] = []

    async def on_delta(delta: MasterDelta) -> None:
        emitted.append(delta)
        lock_held_during_callback.append(projector._state_lock.locked())  # noqa: SLF001
        if len(emitted) == 1:
            delta_entered.set()
            await release_delta.wait()

    projector = MasterProjector(
        MasterEventRepo(db),
        CopyTradeRepo(db),
        OrderLinkRepo(db),
        SettingsRepo(db),
        on_delta,
    )

    first_task = asyncio.create_task(
        projector.apply_raw(_order_trade("0.5", event_time=1001, order_id=1))
    )
    await asyncio.wait_for(delta_entered.wait(), timeout=2)

    # While first on_delta is suspended, _state_lock MUST be free so a second
    # frame can update projector.state without blocking.
    assert lock_held_during_callback == [False]
    await asyncio.wait_for(
        projector.apply_raw(_order_trade("0.75", event_time=1002, order_id=2)),
        timeout=2,
    )

    release_delta.set()
    await first_task

    key = PositionKey("BTCUSDT", PosSide.BOTH)
    # First emitted delta must retain its isolated snapshot qty (0.5), NOT mutated to 1.25!
    assert emitted[0].state.positions[key].qty == D("0.5")
    assert emitted[1].state.positions[key].qty == D("1.25")
    assert projector.state.positions[key].qty == D("1.25")
