"""Deterministic regression tests for Wave 5 pre-mainnet executor hardening (EW5-1)."""

from __future__ import annotations

from pathlib import Path

import pytest

from copytradeaster.bridge.protocol import BridgeMasterStatePayload
from copytradeaster.bridge.source import SignalBridgeSource
from copytradeaster.master.projector import MasterDelta
from copytradeaster.storage.database import Database
from copytradeaster.storage.repositories import CopyTradeRepo


def _btc_pos() -> dict:
    return {
        "symbol": "BTCUSDT",
        "pos_side": "LONG",
        "qty": "0.100",
        "entry_price": "90000",
        "mark_price": "90100",
        "leverage": 10,
        "margin_type": "ISOLATED",
        "margin_usdt": "900",
        "deposit_share": "0.09",
    }


def _ms(epoch: str, seq: int, positions: list[dict]) -> BridgeMasterStatePayload:
    return BridgeMasterStatePayload.model_validate(
        {
            "schema_version": 1,
            "source": "pentagonstream",
            "epoch": epoch,
            "seq": seq,
            "sent_at_ms": 1_795_692_600_000 + seq * 1000,
            "captured_at_ms": 1_795_692_600_000 + seq * 1000,
            "stream_is_live": True,
            "is_scrolled": False,
            "assets_value_usdt": "10000.00",
            "positions": positions,
            "events": [],
        }
    )


@pytest.mark.asyncio
async def test_ew5_1_retired_and_stale_seq_master_state_are_strict_readonly_noops(
    tmp_path: Path,
) -> None:
    db = Database(tmp_path / "ew5_1.sqlite3")
    await db.connect()
    try:
        await db.migrate()
        trades = CopyTradeRepo(db)
        now_t = [100.0]
        deltas: list[MasterDelta] = []
        contacts: list[tuple[bool, bool]] = []

        async def _on_delta(d: MasterDelta) -> None:
            deltas.append(d)

        async def _on_contact(is_initial: bool, recovered: bool) -> None:
            contacts.append((is_initial, recovered))

        src = SignalBridgeSource(
            trades=trades,
            on_delta=_on_delta,
            on_contact=_on_contact,
            stale_seconds=10.0,
            clock=lambda: now_t[0],
            wall_clock_ms=lambda: int(now_t[0] * 1000),
        )

        # Boot ep-1, then ep-2 takes over at seq=10 -> ep-1 is retired.
        await src.apply_master_state(_ms("ep-1", 1, [_btc_pos()]))
        now_t[0] = 101.0
        await src.apply_master_state(_ms("ep-2", 10, [_btc_pos()]))
        assert src.epoch == "ep-2"
        assert src.last_seq == 10
        assert src.is_fresh() is True
        contact_before = src.last_contact_monotonic
        event_time_before = src.state.event_time
        contacts.clear()
        deltas.clear()

        # Active publisher ep-2 goes silent past stale_seconds -> bridge_stale=True.
        now_t[0] = 116.0
        assert src.is_fresh() is False
        assert src.health().bridge_stale is True

        # Part A: Retired ep-1 master-state must NOT refresh contact or clear bridge_stale.
        r_retired = await src.apply_master_state(_ms("ep-1", 2, [_btc_pos()]))
        assert r_retired.status == "duplicate"
        assert r_retired.recovered_from_stale is False
        assert src.is_fresh() is False
        assert src.health().bridge_stale is True
        assert src.last_contact_monotonic == contact_before
        assert src.state.event_time == event_time_before
        assert contacts == []
        assert deltas == []

        # Part B: Stale same-epoch seq=8 < 10 must NOT refresh contact or clear bridge_stale.
        r_old_seq = await src.apply_master_state(_ms("ep-2", 8, [_btc_pos()]))
        assert r_old_seq.status == "duplicate"
        assert r_old_seq.recovered_from_stale is False
        assert src.is_fresh() is False
        assert src.health().bridge_stale is True
        assert src.last_contact_monotonic == contact_before
        assert src.state.event_time == event_time_before
        assert contacts == []
        assert deltas == []

        # Positive control: Exact current-epoch current-seq duplicate (ep-2, seq=10) DOES recover.
        r_exact = await src.apply_master_state(_ms("ep-2", 10, [_btc_pos()]))
        assert r_exact.status == "duplicate"
        assert r_exact.recovered_from_stale is True
        assert src.is_fresh() is True
        assert src.health().bridge_stale is False
        assert contacts == [(False, True)]
        assert len(deltas) == 1 and deltas[0].changed_symbols == frozenset({"*"})
    finally:
        await db.close()
