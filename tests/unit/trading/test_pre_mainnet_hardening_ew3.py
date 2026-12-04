"""Deterministic regression tests for Wave 3 pre-mainnet executor hardening (EW3-1..EW3-2)."""

from __future__ import annotations

from pathlib import Path

import pytest

from copytradeaster.bridge.protocol import BridgeHeartbeatPayload, BridgeMasterStatePayload
from copytradeaster.bridge.source import SignalBridgeSource
from copytradeaster.master.projector import MasterDelta
from copytradeaster.storage.database import Database
from copytradeaster.storage.repositories import CopyTradeRepo, SettingsRepo


def _pos(sym: str, price: str = "50000") -> dict:
    return {
        "symbol": sym,
        "pos_side": "LONG",
        "qty": "0.100",
        "entry_price": price,
        "mark_price": price,
        "leverage": 50,
        "margin_type": "ISOLATED",
        "margin_usdt": "100",
        "deposit_share": "0.10",
    }


def _ms(
    epoch: str,
    seq: int,
    positions: list[dict],
    *,
    is_scrolled: bool = False,
    events: list[dict] | None = None,
    ts: int = 1_796_300_000_000,
) -> BridgeMasterStatePayload:
    return BridgeMasterStatePayload.model_validate(
        {
            "schema_version": 1,
            "source": "pentagonstream",
            "epoch": epoch,
            "seq": seq,
            "sent_at_ms": ts + seq * 1000,
            "captured_at_ms": ts + seq * 1000,
            "stream_is_live": True,
            "is_scrolled": is_scrolled,
            "assets_value_usdt": "1000",
            "positions": positions,
            "events": events or [],
        }
    )


def _hb(
    epoch: str,
    seq: int,
    active_positions: int,
    *,
    ts: int = 1_796_300_000_000,
) -> BridgeHeartbeatPayload:
    return BridgeHeartbeatPayload.model_validate(
        {
            "schema_version": 1,
            "source": "pentagonstream",
            "epoch": epoch,
            "seq": seq,
            "sent_at_ms": ts + seq * 1000,
            "stream_is_live": True,
            "active_positions": active_positions,
        }
    )


@pytest.mark.asyncio
async def test_ew3_1_double_restart_supersedes_abandoned_epoch_and_rejects_retired(
    tmp_path: Path,
) -> None:
    db = Database(tmp_path / "ew3_1.sqlite3")
    await db.connect()
    try:
        await db.migrate()
        trades = CopyTradeRepo(db)
        settings = SettingsRepo(db)
        now_t = [100.0]

        async def _noop(_d: MasterDelta) -> None:
            return None

        src = SignalBridgeSource(
            trades=trades,
            on_delta=_noop,
            stale_seconds=45.0,
            clock=lambda: now_t[0],
            settings=settings,
        )

        # 1. Normal ep-1 seq=1 open.
        await src.apply_master_state(_ms("ep-1", 1, [_pos("BTCUSDT")]))
        assert src.is_fresh() is True
        assert src.active_position_count() == 1

        # 2. First restart announces ep-2 via heartbeat, then publisher restarts again -> ep-3.
        hb2 = await src.apply_heartbeat(_hb("ep-2", 1, 1))
        assert hb2.bridge_stale is True
        assert src.is_fresh() is False

        # Delayed ep-1 frame is still rejected while waiting for resync.
        r_late_ep1 = await src.apply_master_state(_ms("ep-1", 2, []))
        assert r_late_ep1.status == "duplicate"
        assert src.active_position_count() == 1

        # 3. Brand-new unseen ep-3 master-state supersedes abandoned ep-2 cleanly.
        r3_1 = await src.apply_master_state(_ms("ep-3", 1, [_pos("BTCUSDT")]))
        assert r3_1.status == "applied"
        assert r3_1.recovered_from_stale is True
        assert src.epoch == "ep-3"
        assert src.is_fresh() is True

        # 4. Subsequent ep-3 close and heartbeat apply cleanly (no deadlock!).
        r3_2 = await src.apply_master_state(_ms("ep-3", 2, []))
        assert r3_2.status == "applied"
        assert src.active_position_count() == 0
        hb3_2 = await src.apply_heartbeat(_hb("ep-3", 2, 0))
        assert hb3_2.bridge_stale is False
        assert src.is_fresh() is True

        # 5. Late frames/heartbeats from retired ep-1 and abandoned ep-2 never rollback or stall.
        assert (await src.apply_master_state(_ms("ep-2", 1, [_pos("BTCUSDT")]))).status == (
            "duplicate"
        )
        hb_late_ep2 = await src.apply_heartbeat(_hb("ep-2", 2, 1))
        assert hb_late_ep2.bridge_stale is False
        assert src.epoch == "ep-3"
        assert src.is_fresh() is True
        assert src.active_position_count() == 0

        # 6. Crash/restart during a same-epoch seq_ahead resync supersedes old expected seq.
        hb3_ahead = await src.apply_heartbeat(_hb("ep-3", 9, 1))
        assert hb3_ahead.bridge_stale is True
        assert src.is_fresh() is False
        r4_1 = await src.apply_master_state(_ms("ep-4", 1, []))
        assert r4_1.status == "applied"
        assert src.epoch == "ep-4"
        assert src.is_fresh() is True

        # 7. Chained heartbeats (hb(ep-5) -> hb(ep-6)) retire ep-5 and heal cleanly on ms(ep-6).
        await src.apply_heartbeat(_hb("ep-5", 1, 1))
        await src.apply_heartbeat(_hb("ep-6", 2, 1))
        assert (await src.apply_master_state(_ms("ep-5", 1, [_pos("BTCUSDT")]))).status == (
            "duplicate"
        )
        r6_2 = await src.apply_master_state(_ms("ep-6", 2, [_pos("BTCUSDT")]))
        assert r6_2.status == "applied"
        assert src.epoch == "ep-6"
        assert src.is_fresh() is True
    finally:
        await db.close()


@pytest.mark.asyncio
async def test_ew3_2_scrolled_heartbeat_count_tolerance_and_strict_unscrolled_check(
    tmp_path: Path,
) -> None:
    db = Database(tmp_path / "ew3_2.sqlite3")
    await db.connect()
    try:
        await db.migrate()
        trades = CopyTradeRepo(db)
        settings = SettingsRepo(db)
        now_t = [100.0]

        async def _noop(_d: MasterDelta) -> None:
            return None

        # Case A: Fresh boot while scrolled (3 tracked in hb, 2 visible in master-state).
        src_a = SignalBridgeSource(
            trades=trades,
            on_delta=_noop,
            stale_seconds=45.0,
            clock=lambda: now_t[0],
            settings=settings,
        )
        await src_a.apply_master_state(
            _ms("ep-1", 1, [_pos("BTCUSDT"), _pos("ETHUSDT", "3000")], is_scrolled=True)
        )
        assert src_a.is_fresh() is True
        assert src_a.active_position_count() == 2

        hb_a = await src_a.apply_heartbeat(_hb("ep-1", 1, 3))
        assert hb_a.bridge_stale is False
        assert src_a.is_fresh() is True

        # Case B: Heartbeat arrives first on new_epoch while scrolled (3 tracked, 2 visible).
        src_b = SignalBridgeSource(
            trades=trades,
            on_delta=_noop,
            stale_seconds=45.0,
            clock=lambda: now_t[0],
            settings=settings,
        )
        await src_b.apply_master_state(_ms("ep-1", 1, [_pos("BTCUSDT")], is_scrolled=False))
        hb_b = await src_b.apply_heartbeat(_hb("ep-2", 1, 3))
        assert hb_b.bridge_stale is True
        r_b = await src_b.apply_master_state(
            _ms("ep-2", 1, [_pos("BTCUSDT"), _pos("ETHUSDT", "3000")], is_scrolled=True)
        )
        assert r_b.status == "applied"
        assert r_b.recovered_from_stale is True
        assert src_b.is_fresh() is True

        # Case C: Under is_scrolled=True, local_active > hb.active_positions STILL trips mismatch!
        await src_b.apply_master_state(
            _ms(
                "ep-2",
                2,
                [_pos("BTCUSDT"), _pos("ETHUSDT", "3000"), _pos("SOLUSDT", "100")],
                is_scrolled=True,
            )
        )
        assert src_b.active_position_count() == 3
        hb_drop = await src_b.apply_heartbeat(_hb("ep-2", 2, 2))
        assert hb_drop.bridge_stale is True
        assert src_b.is_fresh() is False

        # Stale resync still holding 3 (> 2) stays stale.
        await src_b.apply_master_state(
            _ms("ep-2", 2, [_pos("BTCUSDT"), _pos("ETHUSDT", "3000")], is_scrolled=True)
        )
        assert src_b.active_position_count() == 3
        assert src_b.is_fresh() is False

        # Resync explicitly closing SOL brings active_count to 2 <= 2 and heals!
        r_heal = await src_b.apply_master_state(
            _ms(
                "ep-2",
                2,
                [_pos("BTCUSDT"), _pos("ETHUSDT", "3000")],
                is_scrolled=True,
                events=[
                    {
                        "event_type": "CLOSED",
                        "symbol": "SOLUSDT",
                        "pos_side": "LONG",
                        "occurred_at_ms": 1_796_300_002_000,
                    }
                ],
            )
        )
        assert r_heal.status == "applied"
        assert r_heal.recovered_from_stale is True
        assert src_b.active_position_count() == 2
        assert src_b.is_fresh() is True

        # Case D: Unscrolled frames keep strict equality (local=1 != hb=2 triggers mismatch).
        src_d = SignalBridgeSource(
            trades=trades,
            on_delta=_noop,
            stale_seconds=45.0,
            clock=lambda: now_t[0],
            settings=settings,
        )
        await src_d.apply_master_state(_ms("ep-3", 1, [_pos("BTCUSDT")], is_scrolled=False))
        hb_d = await src_d.apply_heartbeat(_hb("ep-3", 1, 2))
        assert hb_d.bridge_stale is True
        assert src_d.is_fresh() is False
        await src_d.apply_master_state(_ms("ep-3", 1, [_pos("BTCUSDT")], is_scrolled=False))
        assert src_d.is_fresh() is False
        r_d = await src_d.apply_master_state(
            _ms("ep-3", 1, [_pos("BTCUSDT"), _pos("ETHUSDT", "3000")], is_scrolled=False)
        )
        assert r_d.status == "applied"
        assert src_d.is_fresh() is True
    finally:
        await db.close()
