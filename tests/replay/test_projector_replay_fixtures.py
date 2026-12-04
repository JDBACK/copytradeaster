"""Replay every tests/replay/fixtures/*.json through the projector and verify expected snapshots."""

from __future__ import annotations

import json
from decimal import Decimal
from pathlib import Path

import pytest

from copytradeaster.master.projector import MasterProjector
from copytradeaster.storage.database import Database
from copytradeaster.storage.repositories import (
    CopyTradeRepo,
    MasterEventRepo,
    OrderLinkRepo,
    SettingsRepo,
)

FIXTURES = Path(__file__).parent / "fixtures"


@pytest.mark.parametrize("fixture_path", sorted(FIXTURES.glob("*.json")), ids=lambda p: p.name)
async def test_replay_fixture(fixture_path: Path, db: Database):
    payload = json.loads(fixture_path.read_text())

    async def on_delta(_delta):
        return None

    proj = MasterProjector(
        MasterEventRepo(db), CopyTradeRepo(db), OrderLinkRepo(db), SettingsRepo(db), on_delta
    )
    for raw in payload["events"]:
        await proj.apply_raw(raw)
    expected, state = payload["expected"], proj.state
    got_pos = {
        f"{k.symbol}:{k.pos_side}": {
            "qty": str(p.qty.quantize(Decimal("0.001"))),
            "leverage": p.leverage,
            "stop": p.stop.stop_price if p.stop else None,
            "tp": p.take_profit.stop_price if p.take_profit else None,
        }
        for k, p in state.positions.items()
        if p.qty != 0 or p.stop is not None or p.take_profit is not None
    }
    for key, want in expected["positions"].items():
        assert key in got_pos, f"{fixture_path.name}: missing {key}: {got_pos}"
        got = got_pos[key]
        assert got["qty"] == str(Decimal(want["qty"])), (
            f"{fixture_path.name}:{key} qty {got['qty']} != {want['qty']}"
        )
        if "stop" in want:
            assert got["stop"] is not None and got["stop"].quantize(Decimal("1")) == Decimal(
                want["stop"]
            )
    if "available_usdt" in expected:
        assert str(state.available_usdt) == expected["available_usdt"]
    trades = await db.fetchall("SELECT * FROM copy_trades WHERE status='OPEN'")
    assert len(trades) == expected.get("open_trades", 0), (
        f"{fixture_path.name}: open trades {len(trades)}"
    )
