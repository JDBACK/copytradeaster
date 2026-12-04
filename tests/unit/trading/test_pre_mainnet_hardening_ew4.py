"""Deterministic regression tests for Wave 4 pre-mainnet executor hardening (EW4-1)."""

from __future__ import annotations

from pathlib import Path

import pytest

from copytradeaster.bridge.protocol import BridgeHeartbeatPayload, BridgeMasterStatePayload
from copytradeaster.bridge.source import SignalBridgeSource
from copytradeaster.master.projector import MasterDelta
from copytradeaster.storage.database import Database
from copytradeaster.storage.repositories import CopyTradeRepo, SettingsRepo


def _btc_pos() -> dict:
    return {
        "symbol": "BTCUSDT",
        "pos_side": "LONG",
        "qty": "0.100",
        "entry_price": "50000",
        "mark_price": "50100",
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
    stream_is_live: bool = True,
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
            "stream_is_live": stream_is_live,
            "is_scrolled": False,
            "assets_value_usdt": "1000",
            "positions": positions,
            "events": [],
        }
    )


def _hb(
    epoch: str,
    seq: int,
    active_positions: int,
    *,
    stream_is_live: bool = True,
    ts: int = 1_796_300_000_000,
) -> BridgeHeartbeatPayload:
    return BridgeHeartbeatPayload.model_validate(
        {
            "schema_version": 1,
            "source": "pentagonstream",
            "epoch": epoch,
            "seq": seq,
            "sent_at_ms": ts + seq * 1000,
            "stream_is_live": stream_is_live,
            "active_positions": active_positions,
        }
    )


@pytest.mark.asyncio
async def test_ew4_1_stale_same_epoch_heartbeat_noop_for_offline_and_post_close(
    tmp_path: Path,
) -> None:
    db = Database(tmp_path / "ew4_1.sqlite3")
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

        # Part A: Stream goes offline at seq=11; delayed pre-offline hb(seq=10, live=True)
        # must NOT flip stream_is_live back to True or refresh last contact.
        await src.apply_master_state(_ms("ep-1", 10, [_btc_pos()], stream_is_live=True))
        assert src.state.stream_is_live is True

        now_t[0] = 110.0
        await src.apply_master_state(_ms("ep-1", 11, [_btc_pos()], stream_is_live=False))
        assert src.last_seq == 11
        assert src.state.stream_is_live is False
        contact_before = src._last_contact_monotonic

        now_t[0] = 120.0
        hb_old_live = await src.apply_heartbeat(_hb("ep-1", 10, 1, stream_is_live=True))
        assert hb_old_live.stream_is_live is False
        assert hb_old_live.bridge_stale is False
        assert src.state.stream_is_live is False
        assert src._stream_is_live is False
        assert src._last_contact_monotonic == contact_before

        # Part B: Leader closes BTCUSDT at seq=12 (active=0); delayed pre-close
        # hb(seq=11, active=1) must NOT trip count_mismatch or stall bridge in bridge_stale=True.
        await src.apply_master_state(_ms("ep-1", 12, [], stream_is_live=True))
        assert src.last_seq == 12
        assert src.active_position_count() == 0
        assert src.is_fresh() is True

        hb_preclose = await src.apply_heartbeat(_hb("ep-1", 11, 1, stream_is_live=True))
        assert hb_preclose.bridge_stale is False
        assert src._resync_required is False
        assert src._resync_expected_active is None
        assert src.is_fresh() is True

        # Part C: While single-tick hb(seq=13, offline) is pending ahead of ms(seq=13),
        # an older duplicate hb(seq=12, live=True) must NOT flip stream_is_live back to True.
        await src.apply_heartbeat(_hb("ep-1", 13, 0, stream_is_live=False))
        assert src.state.stream_is_live is False
        hb_older_dup = await src.apply_heartbeat(_hb("ep-1", 12, 0, stream_is_live=True))
        assert hb_older_dup.stream_is_live is False
        assert src.state.stream_is_live is False

        # Part D: During pending new-epoch resync (ep-2 seq=7 offline), an older delayed
        # hb(ep-2, seq=4, live=True) must NOT flip stream_is_live or lower expected seq.
        await src.apply_heartbeat(_hb("ep-2", 7, 1, stream_is_live=False))
        assert src.state.stream_is_live is False
        assert src._resync_expected_seq == 7
        hb_ep2_old = await src.apply_heartbeat(_hb("ep-2", 4, 0, stream_is_live=True))
        assert hb_ep2_old.stream_is_live is False
        assert src.state.stream_is_live is False
        assert src._resync_expected_seq == 7
    finally:
        await db.close()
