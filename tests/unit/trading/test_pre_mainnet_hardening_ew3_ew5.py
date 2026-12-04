"""Regression tests for Waves 3–5 pre-mainnet Signal Bridge hardening (EW3-1..EW5-1)."""

from __future__ import annotations

from copytradeaster.bridge.source import SignalBridgeSource
from copytradeaster.master.projector import MasterDelta
from copytradeaster.storage.database import Database
from copytradeaster.storage.repositories import CopyTradeRepo, SettingsRepo
from tests.unit.trading._pentagon_helpers import bridge_frame, bridge_hb, bridge_pos


def _pos(sym: str, price: str = "50000") -> dict:
    return bridge_pos(sym, entry=price, mark=price, margin="100", share="0.10", sl=None, tp=None)


def _ms(epoch: str, seq: int, positions: list[dict], **kw):
    return bridge_frame(seq, positions, epoch=epoch, **kw)


def _hb(epoch: str, seq: int, active_positions: int, **kw):
    return bridge_hb(seq, epoch=epoch, active_positions=active_positions, **kw)


async def _noop(_d: MasterDelta) -> None:
    return None


async def test_ew3_1_double_restart_supersedes_abandoned_epoch_and_rejects_retired(
    db: Database,
) -> None:
    trades, settings = CopyTradeRepo(db), SettingsRepo(db)
    now_t = [100.0]
    src = SignalBridgeSource(
        trades=trades,
        on_delta=_noop,
        stale_seconds=45.0,
        clock=lambda: now_t[0],
        settings=settings,
    )

    await src.apply_master_state(_ms("ep-1", 1, [_pos("BTCUSDT")]))
    assert src.is_fresh() is True and src.active_position_count() == 1

    hb2 = await src.apply_heartbeat(_hb("ep-2", 1, 1))
    assert hb2.bridge_stale is True and src.is_fresh() is False

    r_late_ep1 = await src.apply_master_state(_ms("ep-1", 2, []))
    assert r_late_ep1.status == "duplicate" and src.active_position_count() == 1

    r3_1 = await src.apply_master_state(_ms("ep-3", 1, [_pos("BTCUSDT")]))
    assert r3_1.status == "applied" and r3_1.recovered_from_stale is True
    assert src.epoch == "ep-3" and src.is_fresh() is True

    r3_2 = await src.apply_master_state(_ms("ep-3", 2, []))
    assert r3_2.status == "applied" and src.active_position_count() == 0
    hb3_2 = await src.apply_heartbeat(_hb("ep-3", 2, 0))
    assert hb3_2.bridge_stale is False and src.is_fresh() is True

    assert (await src.apply_master_state(_ms("ep-2", 1, [_pos("BTCUSDT")]))).status == "duplicate"
    hb_late_ep2 = await src.apply_heartbeat(_hb("ep-2", 2, 1))
    assert hb_late_ep2.bridge_stale is False
    assert src.epoch == "ep-3" and src.is_fresh() is True and src.active_position_count() == 0

    hb3_ahead = await src.apply_heartbeat(_hb("ep-3", 9, 1))
    assert hb3_ahead.bridge_stale is True and src.is_fresh() is False
    r4_1 = await src.apply_master_state(_ms("ep-4", 1, []))
    assert r4_1.status == "applied" and src.epoch == "ep-4" and src.is_fresh() is True

    await src.apply_heartbeat(_hb("ep-5", 1, 1))
    await src.apply_heartbeat(_hb("ep-6", 2, 1))
    assert (await src.apply_master_state(_ms("ep-5", 1, [_pos("BTCUSDT")]))).status == "duplicate"
    r6_2 = await src.apply_master_state(_ms("ep-6", 2, [_pos("BTCUSDT")]))
    assert r6_2.status == "applied" and src.epoch == "ep-6" and src.is_fresh() is True


async def test_ew3_2_scrolled_heartbeat_count_tolerance_and_strict_unscrolled_check(
    db: Database,
) -> None:
    trades, settings = CopyTradeRepo(db), SettingsRepo(db)
    now_t = [100.0]

    def _mk() -> SignalBridgeSource:
        return SignalBridgeSource(
            trades=trades,
            on_delta=_noop,
            stale_seconds=45.0,
            clock=lambda: now_t[0],
            settings=settings,
        )

    src_a = _mk()
    await src_a.apply_master_state(
        _ms("ep-1", 1, [_pos("BTCUSDT"), _pos("ETHUSDT", "3000")], is_scrolled=True)
    )
    assert src_a.is_fresh() is True and src_a.active_position_count() == 2
    assert (await src_a.apply_heartbeat(_hb("ep-1", 1, 3))).bridge_stale is False
    assert src_a.is_fresh() is True

    src_b = _mk()
    await src_b.apply_master_state(_ms("ep-1", 1, [_pos("BTCUSDT")], is_scrolled=False))
    assert (await src_b.apply_heartbeat(_hb("ep-2", 1, 3))).bridge_stale is True
    r_b = await src_b.apply_master_state(
        _ms("ep-2", 1, [_pos("BTCUSDT"), _pos("ETHUSDT", "3000")], is_scrolled=True)
    )
    assert r_b.status == "applied" and r_b.recovered_from_stale is True and src_b.is_fresh() is True

    await src_b.apply_master_state(
        _ms(
            "ep-2",
            2,
            [_pos("BTCUSDT"), _pos("ETHUSDT", "3000"), _pos("SOLUSDT", "100")],
            is_scrolled=True,
        )
    )
    assert src_b.active_position_count() == 3
    assert (await src_b.apply_heartbeat(_hb("ep-2", 2, 2))).bridge_stale is True
    assert src_b.is_fresh() is False

    await src_b.apply_master_state(
        _ms("ep-2", 2, [_pos("BTCUSDT"), _pos("ETHUSDT", "3000")], is_scrolled=True)
    )
    assert src_b.active_position_count() == 3 and src_b.is_fresh() is False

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
    assert r_heal.status == "applied" and r_heal.recovered_from_stale is True
    assert src_b.active_position_count() == 2 and src_b.is_fresh() is True

    src_d = _mk()
    await src_d.apply_master_state(_ms("ep-3", 1, [_pos("BTCUSDT")], is_scrolled=False))
    assert (await src_d.apply_heartbeat(_hb("ep-3", 1, 2))).bridge_stale is True
    assert src_d.is_fresh() is False
    await src_d.apply_master_state(_ms("ep-3", 1, [_pos("BTCUSDT")], is_scrolled=False))
    assert src_d.is_fresh() is False
    r_d = await src_d.apply_master_state(
        _ms("ep-3", 1, [_pos("BTCUSDT"), _pos("ETHUSDT", "3000")], is_scrolled=False)
    )
    assert r_d.status == "applied" and src_d.is_fresh() is True


async def test_ew4_1_stale_same_epoch_heartbeat_noop_for_offline_and_post_close(
    db: Database,
) -> None:
    trades, settings = CopyTradeRepo(db), SettingsRepo(db)
    now_t = [100.0]
    src = SignalBridgeSource(
        trades=trades,
        on_delta=_noop,
        stale_seconds=45.0,
        clock=lambda: now_t[0],
        settings=settings,
    )
    btc = bridge_pos(
        "BTCUSDT", entry="50000", mark="50100", margin="100", share="0.10", sl=None, tp=None
    )

    await src.apply_master_state(_ms("ep-1", 10, [btc], live=True))
    assert src.state.stream_is_live is True

    now_t[0] = 110.0
    await src.apply_master_state(_ms("ep-1", 11, [btc], live=False))
    assert src.last_seq == 11 and src.state.stream_is_live is False
    contact_before = src._last_contact_monotonic

    now_t[0] = 120.0
    hb_old_live = await src.apply_heartbeat(_hb("ep-1", 10, 1, live=True))
    assert hb_old_live.stream_is_live is False and hb_old_live.bridge_stale is False
    assert src.state.stream_is_live is False and src._stream_is_live is False
    assert src._last_contact_monotonic == contact_before

    await src.apply_master_state(_ms("ep-1", 12, [], live=True))
    assert src.last_seq == 12 and src.active_position_count() == 0 and src.is_fresh() is True

    hb_preclose = await src.apply_heartbeat(_hb("ep-1", 11, 1, live=True))
    assert hb_preclose.bridge_stale is False and src._resync_required is False
    assert src._resync_expected_active is None and src.is_fresh() is True

    await src.apply_heartbeat(_hb("ep-1", 13, 0, live=False))
    assert src.state.stream_is_live is False
    hb_older_dup = await src.apply_heartbeat(_hb("ep-1", 12, 0, live=True))
    assert hb_older_dup.stream_is_live is False and src.state.stream_is_live is False

    await src.apply_heartbeat(_hb("ep-2", 7, 1, live=False))
    assert src.state.stream_is_live is False and src._resync_expected_seq == 7
    hb_ep2_old = await src.apply_heartbeat(_hb("ep-2", 4, 0, live=True))
    assert hb_ep2_old.stream_is_live is False and src.state.stream_is_live is False
    assert src._resync_expected_seq == 7


async def test_ew5_1_retired_and_stale_seq_master_state_are_strict_readonly_noops(
    db: Database,
) -> None:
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
    btc = bridge_pos(
        "BTCUSDT",
        entry="90000",
        mark="90100",
        leverage=10,
        margin="900",
        share="0.09",
        sl=None,
        tp=None,
    )

    await src.apply_master_state(_ms("ep-1", 1, [btc], assets_value_usdt="10000.00"))
    now_t[0] = 101.0
    await src.apply_master_state(_ms("ep-2", 10, [btc], assets_value_usdt="10000.00"))
    assert src.epoch == "ep-2" and src.last_seq == 10 and src.is_fresh() is True
    contact_before, event_time_before = src.last_contact_monotonic, src.state.event_time
    contacts.clear()
    deltas.clear()

    now_t[0] = 116.0
    assert src.is_fresh() is False and src.health().bridge_stale is True

    r_retired = await src.apply_master_state(_ms("ep-1", 2, [btc], assets_value_usdt="10000.00"))
    assert r_retired.status == "duplicate" and r_retired.recovered_from_stale is False
    assert src.is_fresh() is False and src.health().bridge_stale is True
    assert (
        src.last_contact_monotonic == contact_before and src.state.event_time == event_time_before
    )
    assert contacts == [] and deltas == []

    r_old_seq = await src.apply_master_state(_ms("ep-2", 8, [btc], assets_value_usdt="10000.00"))
    assert r_old_seq.status == "duplicate" and r_old_seq.recovered_from_stale is False
    assert src.is_fresh() is False and src.health().bridge_stale is True
    assert (
        src.last_contact_monotonic == contact_before and src.state.event_time == event_time_before
    )
    assert contacts == [] and deltas == []

    r_exact = await src.apply_master_state(_ms("ep-2", 10, [btc], assets_value_usdt="10000.00"))
    assert r_exact.status == "duplicate" and r_exact.recovered_from_stale is True
    assert src.is_fresh() is True and src.health().bridge_stale is False
    assert contacts == [(False, True)]
    assert len(deltas) == 1 and deltas[0].changed_symbols == frozenset({"*"})
