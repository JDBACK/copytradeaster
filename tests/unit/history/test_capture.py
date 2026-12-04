from __future__ import annotations

import asyncio
import json
from dataclasses import replace
from decimal import Decimal as D
from unittest.mock import AsyncMock

import pytest

from copytradeaster.domain.models import PosSide
from copytradeaster.history.capture import read_boundary
from copytradeaster.history.reader import Span, Window, WindowRead
from copytradeaster.history.reconcile import HistoryReconciliationError
from copytradeaster.history.sync import HistorySynchronizer
from copytradeaster.storage.episodes import EpisodeRepository
from copytradeaster.storage.events import EventRepository
from copytradeaster.storage.history import HistoryScope
from tests.unit.history import conftest as h

W0 = h.W0


def _reader(rows=(), window=W0):
    r = AsyncMock()
    r.fills.return_value = WindowRead(tuple(rows), (window,), (), (), 1)
    return r


def _sleeper():
    slept: list[float] = []

    async def fake_sleep(delay: float) -> None:
        slept.append(delay)

    return slept, fake_sleep


async def _cap_pub(db, history, scope, reader, clocks, *, window=W0, events=False, **kw):
    snaps = h.StaticSnapshots([h.position()], account_id="a")
    sync = HistorySynchronizer(reader, history)
    cap = h.capture_for(db, history, events=events)
    return await cap.capture_and_publish(
        scope,
        "BTCUSDT",
        window,
        snapshots=snaps,
        synchronizer=sync,
        clock_ms=h.manual_clock(clocks),
        **kw,
    )


async def _sched(cap, scope, sync, snaps, now_ms, clocks=None, **kw):
    extra = {"clock_ms": h.manual_clock(clocks)} if clocks is not None else {}
    return await cap.run_scheduled(
        scope, "BTCUSDT", snapshots=snaps, synchronizer=sync, now_ms=now_ms, **extra, **kw
    )


async def _mode_switch(history, cap, scope):
    rows = [h.fill(10, "BUY", "2", leg="LONG"), h.fill(20, "SELL", "2", "110", "5", leg="LONG")]
    await h.commit_fills(history, scope, rows)
    hb = h.hedge_boundary()
    ha = replace(hb, request_started=2200, response_received=2300)
    (hedge,) = await h.pub_reconciled(cap, scope, before=hb, after=ha)
    assert hedge.episode.position_side is PosSide.LONG
    mw = Window(101, 300)
    await h.commit_fills(
        history, scope, [h.fill(150, "BUY", "3"), h.fill(250, "SELL", "3", "120", "30")], mw
    )
    flat = h.position("0")
    ow_b, ow_a = h.boundary(flat), h.boundary(flat, 2400, 2500)
    stored = await h.pub_reconciled(cap, scope, window=mw, before=ow_b, after=ow_a, cutoff=300)
    return hedge, stored, ow_b, ow_a


class TestPublishReconciled:
    async def test_publish_zero_seed_open_episode_and_republish_is_stable(self, storage):
        db, history, scope = storage
        await h.commit_fills(history, scope, [h.fill(60, "BUY", "1")])
        cap = h.capture_for(db, history)
        first = await h.pub_reconciled(cap, scope)
        ep = first[0].episode
        assert len(first) == 1 and ep.quality == "complete" and ep.remaining_qty == D(1)
        assert ep.opened_at == 60 and ep.closed_at is None
        assert await h.pub_reconciled(cap, scope) == first

    @pytest.mark.parametrize(
        ("commit_win", "after_fn", "match"),
        [
            (W0, lambda: h.after_boundary(h.position("2", update_time=150)), None),
            (
                W0,
                lambda: replace(h.boundary(), request_started=150, response_received=160),
                "bracketed",
            ),
            (Window(50, 70), h.after_boundary, "gap"),
        ],
        ids=["changed_position", "unbracketed_cutoff", "incomplete_coverage"],
    )
    async def test_refuses_invalid_boundary_or_coverage_without_publishing(
        self, storage, commit_win, after_fn, match
    ):
        db, history, scope = storage
        await h.commit_fills(history, scope, [h.fill(60, "BUY", "1")], commit_win)
        with pytest.raises(HistoryReconciliationError, match=match):
            await h.pub_reconciled(h.capture_for(db, history), scope, after=after_fn())
        assert await db.fetchall("SELECT * FROM follower_episodes") == []

    async def test_nonzero_seed_keeps_stable_placeholder_ref(self, storage):
        db, history, scope = storage
        await h.commit_fills(history, scope, [h.fill(60, "BUY", "2")])
        cap, row = h.capture_for(db, history), h.position("5")
        first = await h.pub_reconciled(cap, scope, row)
        ep = first[0].episode
        assert len(first) == 1 and ep.quality == "partial_history"
        assert ep.opened_at is None and ep.remaining_qty == D(5)
        second = await h.pub_reconciled(cap, scope, row)
        assert second == first and second[0].episode.public_ref == ep.public_ref

    async def test_ending_mismatch_refuses_without_erasing_prior(self, storage):
        db, history, scope = storage
        await h.commit_fills(history, scope, [h.fill(60, "BUY", "1")])
        cap = h.capture_for(db, history)
        first = await h.pub_reconciled(cap, scope)
        with pytest.raises(HistoryReconciliationError):
            await h.pub_reconciled(cap, scope, after=h.after_boundary(h.position("9")))
        assert await EpisodeRepository(db).get(scope, first[0].episode.public_ref) == first[0]

    async def test_other_position_mode_book_fills_do_not_block_publication(self, storage):
        db, history, scope = storage
        rows = [
            h.fill(10, "BUY", "1"),
            h.fill(20, "BUY", "2", leg="LONG"),
            h.fill(30, "SELL", "2", "110", "5", leg="LONG"),
        ]
        await h.commit_fills(history, scope, rows)
        hb = h.hedge_boundary()
        ha = replace(hb, request_started=2200, response_received=2300)
        stored = await h.pub_reconciled(h.capture_for(db, history), scope, before=hb, after=ha)
        ep = stored[0].episode
        assert len(stored) == 1 and ep.position_side is PosSide.LONG
        assert (
            ep.quality == "complete" and ep.remaining_qty == D(0) and ep.realized_pnl_gross == D(5)
        )
        assert {a.trade_id for a in ep.allocations} == {20, 30}

    async def test_concurrent_captures_serialize_to_one_result(self, storage):
        db, history, scope = storage
        await h.commit_fills(history, scope, [h.fill(60, "BUY", "1")])
        cap = h.capture_for(db, history)
        first, second = await asyncio.gather(
            h.pub_reconciled(cap, scope), h.pub_reconciled(cap, scope)
        )
        assert first == second

    async def test_position_mode_switch_replays_the_new_book(self, storage):
        db, history, scope = storage
        hedge, stored, _, _ = await _mode_switch(history, h.capture_for(db, history), scope)
        by_side = {r.episode.position_side: r.episode for r in stored}
        assert set(by_side) == {PosSide.BOTH}
        ow = by_side[PosSide.BOTH]
        assert ow.quality == "complete" and ow.realized_pnl_gross == D(30)
        assert {a.trade_id for a in ow.allocations} == {150, 250}
        assert await EpisodeRepository(db).get(scope, hedge.episode.public_ref) == hedge
        assert await db.fetchall("SELECT * FROM follower_episode_resolutions") == []
        row = await db.fetchone(
            "SELECT cutoff_ms,seeds_json FROM history_projection_boundaries"
            " WHERE account_id=? AND environment=? AND symbol=? AND kind='latest'",
            (scope.account_id, scope.environment, "BTCUSDT"),
        )
        assert row["cutoff_ms"] == 300 and [s["leg"] for s in json.loads(row["seeds_json"])] == [
            "BOTH"
        ]
        assert (await history.projection_state(scope, "BTCUSDT"))[1] is None

    async def test_mode_switch_origin_replays_the_new_book_after_a_late_fact(self, storage):
        db, history, scope = storage
        cap = h.capture_for(db, history)
        hedge, (ow,), ow_b, ow_a = await _mode_switch(history, cap, scope)
        late = [h.fill(280, "BUY", "1"), h.fill(290, "SELL", "1", "130", "3")]
        await h.commit_fills(history, scope, late, Window(270, 300))
        stored = await h.pub_reconciled(
            cap, scope, window=Span(270, 300), before=ow_b, after=ow_a, cutoff=300
        )
        refs = {r.episode.public_ref: r.episode for r in stored}
        assert refs.get(ow.episode.public_ref) == ow.episode
        assert await EpisodeRepository(db).get(scope, hedge.episode.public_ref) == hedge
        assert await db.fetchall("SELECT * FROM follower_episode_resolutions") == []
        assert {a.trade_id for ep in refs.values() for a in ep.allocations} == {150, 250, 280, 290}

    async def test_episode_is_owned_by_account_and_environment(self, storage):
        db, history, scope = storage
        await h.commit_fills(history, scope, [h.fill(60, "BUY", "1")])
        (stored,) = await h.pub_reconciled(h.capture_for(db, history), scope)
        repo = EpisodeRepository(db)
        assert await repo.get(HistoryScope("b", "testnet"), stored.episode.public_ref) is None
        assert await repo.get(HistoryScope("a", "mainnet"), stored.episode.public_ref) is None

    async def test_empty_symbol_rejected_before_exchange_read(self, storage):
        db, history, scope = storage
        cap = h.capture_for(db, history)
        with pytest.raises(ValueError):
            await read_boundary(AsyncMock(), scope, "")
        with pytest.raises(ValueError):
            await cap.publish_reconciled(
                scope, "", W0, before=h.boundary(), after=h.after_boundary(), cutoff=100
            )

    async def test_foreign_symbol_snapshot_cannot_certify_boundary(self, storage):
        _, _, scope = storage
        snaps = h.StaticSnapshots([h.position(symbol="ETHUSDT")], account_id="a")
        with pytest.raises(HistoryReconciliationError):
            await read_boundary(snaps, scope, "BTCUSDT", clock_ms=lambda: 7)

    async def test_publish_reconciled_emits_linked_open_event_once(self, storage):
        db, history, scope = storage
        await h.commit_fills(history, scope, [h.fill(60, "BUY", "1")])
        cap = h.capture_for(db, history, events=True)
        (stored,) = await h.pub_reconciled(cap, scope, recorded_at=5000, notify_eligible=True)
        (row,) = await EventRepository(db).list_owned(scope)
        assert (
            row.event.kind == "POSITION_OPENED" and row.event.trade_ref == stored.episode.public_ref
        )
        assert row.event.recorded_at == 5000 and row.event.notify_eligible is True
        await h.pub_reconciled(cap, scope, recorded_at=5000, notify_eligible=True)
        assert len(await EventRepository(db).list_owned(scope)) == 1

    async def test_partial_start_publishes_close_of_unknown_open(self, storage):
        db, history, scope = storage
        flat, win = h.position("0"), Window(200, 300)
        await h.commit_fills(history, scope, [h.fill(260, "SELL", "2", "100", "20")], win)
        cap = h.capture_for(db, history, events=True)
        (stored,) = await h.pub_reconciled(
            cap,
            scope,
            flat,
            window=win,
            after=h.boundary(flat, 2400, 2500),
            cutoff=300,
            recorded_at=5000,
        )
        assert stored.episode.closed_at == 260 and stored.episode.quality == "partial_history"

    async def test_mid_position_window_publishes_partial_once(self, storage):
        db, history, scope = storage
        await h.commit_fills(history, scope, [h.fill(60, "BUY", "2")])
        cap, row = h.capture_for(db, history, events=True), h.position("5")
        (stored,) = await h.pub_reconciled(cap, scope, row, recorded_at=5000)
        assert stored.episode.quality == "partial_history"
        assert await h.pub_reconciled(cap, scope, row, recorded_at=5000) == (stored,)
        assert len(await db.fetchall("SELECT * FROM follower_episodes")) == 1
        assert [r.event.kind for r in await EventRepository(db).list_owned(scope)] == [
            "POSITION_OPENED"
        ]

    async def test_flat_window_publishes_settled_close(self, storage):
        db, history, scope = storage
        await h.commit_fills(
            history, scope, [h.fill(60, "BUY", "1"), h.fill(70, "SELL", "1", "100", "5")]
        )
        cap = h.capture_for(db, history, events=True)
        (stored,) = await h.pub_reconciled(cap, scope, h.position("0"), recorded_at=5000)
        assert stored.episode.closed_at == 70
        opened, closed = await EventRepository(db).list_owned(scope)
        assert (opened.event.kind, closed.event.kind) == ("POSITION_OPENED", "POSITION_CLOSED")
        assert closed.event.trade_ref == stored.episode.public_ref


class TestCaptureAndPublish:
    async def test_capture_and_publish_wires_import_then_proven_publish(self, storage):
        db, history, scope = storage
        r = _reader([h.fill(60, "BUY", "1")])
        stored, pub = await _cap_pub(db, history, scope, r, [0, 100, 3000, 3100])
        assert pub == Span(0, 100) and len(stored) == 1 and stored[0].episode.remaining_qty == D(1)
        assert len(await history.fills(scope, "BTCUSDT", W0)) == 1

    async def test_fast_import_waits_out_margin_then_publishes(self, storage):
        db, history, scope = storage
        slept, fake_sleep = _sleeper()
        r = _reader([h.fill(60, "BUY", "1")])
        clocks = [0, 100, 150, 160, 2150, 2160]
        stored, pub = await _cap_pub(db, history, scope, r, clocks, sleep=fake_sleep)
        assert pub == Span(0, 100) and len(stored) == 1 and slept == [pytest.approx(1.95)]
        assert len(await history.fills(scope, "BTCUSDT", W0)) == 1

    async def test_short_coverage_defers_without_waiting(self, storage):
        db, history, scope = storage
        await h.commit_fills(history, scope, [], Window(0, 50))
        reader = AsyncMock()
        reader.fills.return_value = WindowRead((), (Window(0, 50),), (Window(51, 100),), (), 1)
        slept, fake_sleep = _sleeper()
        with pytest.raises(HistoryReconciliationError):
            await _cap_pub(db, history, scope, reader, [0, 60, 70, 80], sleep=fake_sleep)
        assert slept == [] and len(await history.fills(scope, "BTCUSDT", W0)) == 0
        assert await db.fetchall("SELECT * FROM follower_episodes") == []

    async def test_stale_window_extends_to_live_edge_and_publishes(self, storage):
        db, history, scope = storage
        await h.commit_fills(history, scope, [], Window(0, 1000))
        reader, seen = AsyncMock(), []
        reader.fills.side_effect = lambda _a, _s, w, request_budget=8: (
            seen.append(w) or WindowRead((h.fill(60, "BUY", "1"),), (w,), (), (), 1)
        )
        slept, fake_sleep = _sleeper()
        clocks = [1_000_000, 1_000_050, 1_000_100, 1_000_150, 1_002_100, 1_002_150]
        stored, pub = await _cap_pub(
            db, history, scope, reader, clocks, window=Window(0, 1000), sleep=fake_sleep
        )
        assert seen == [Window(0, 1_000_050)] and pub == Span(0, 1_000_050)
        assert (
            len(stored) == 1
            and stored[0].episode.remaining_qty == D(1)
            and slept == [pytest.approx(1.95)]
        )

    async def test_capture_and_publish_stamps_record_time_on_events(self, storage):
        db, history, scope = storage
        r = _reader([h.fill(60, "BUY", "1")])
        await _cap_pub(
            db, history, scope, r, [0, 100, 3000, 3100], events=True, notify_eligible=True
        )
        (row,) = await EventRepository(db).list_owned(scope)
        assert row.event.kind == "POSITION_OPENED" and row.event.recorded_at == 3100


class TestScheduledAndLinkage:
    async def test_prepare_returns_none_without_complete_coverage(self, storage):
        db, history, scope = storage
        assert (
            await h.capture_for(db, history, events=True).prepare_window(scope, "BTCUSDT", 100000)
            is None
        )

    async def test_prepare_defers_fresh_frontier_without_exchange_reads(self, storage):
        db, history, scope = storage
        await h.commit_fills(history, scope, [], Window(0, 1000))
        cap = h.capture_for(db, history, events=True)
        assert await cap.prepare_window(scope, "BTCUSDT", 2999) is None
        assert await cap.prepare_window(scope, "BTCUSDT", 3000) == Span(0, 1000)

    async def test_prepare_checkpoint_cannot_hide_dirty_and_clean_frontier_skips(self, storage):
        db, history, scope = storage
        await h.commit_fills(history, scope, [], Window(0, 1000))
        await history.record_capture(scope, "BTCUSDT", start_ms=0, end_ms=1000, now_ms=5000)
        cap, flat = h.capture_for(db, history, events=True), h.position("0")
        assert await cap.prepare_window(scope, "BTCUSDT", 20000) == Span(0, 1000)
        res = await h.pub_reconciled(
            cap,
            scope,
            flat,
            window=Window(0, 1000),
            after=h.boundary(flat, 3100, 3200),
            cutoff=1000,
            recorded_at=3200,
        )
        assert res == ()
        await history.record_capture(scope, "BTCUSDT", start_ms=0, end_ms=1000, now_ms=5500)
        assert await cap.prepare_window(scope, "BTCUSDT", 20000) is None
        await history.record_capture(scope, "BTCUSDT", start_ms=0, end_ms=500, now_ms=6000)
        assert await cap.prepare_window(scope, "BTCUSDT", 20000) == Span(0, 1000)

    async def test_corrective_g1_t1_scheduled_bootstrap_uses_continuous_symbol_coverage(
        self, storage
    ):
        db, history, scope = storage
        reader = h.MutableFillReader([h.fill(1500, "BUY", "1")])
        sync = HistorySynchronizer(reader, history, clock_ms=lambda: 2100)
        await sync.sync_fills(scope, "BTCUSDT", Window(1000, 2000), request_budget=1)
        await h.commit_fills(history, scope, [], Window(0, 5000), symbol="ETHUSDT", checked_at=2100)
        cap, repo = h.capture_for(db, history, events=True), EpisodeRepository(db)
        assert await cap.prepare_window(scope, "BTCUSDT", 20_000) == Span(1000, 2000)
        snaps = h.StaticSnapshots([h.position("1", update_time=1500)])
        assert await _sched(
            cap, scope, sync, snaps, 20_000, [1800, 1900, 4100, 4200], request_budget=1
        )
        origin = await repo.load_boundary(scope, "BTCUSDT", kind="origin")
        assert origin is not None and origin.cutoff_ms == 1000
        assert len(await repo.list_open(scope, symbol="BTCUSDT")) == 1

        other = HistoryScope("b", "testnet")
        reader.rows = [h.fill(3500, "BUY", "1")]
        osync = HistorySynchronizer(reader, history, clock_ms=lambda: 4100)
        await osync.sync_fills(other, "BTCUSDT", Window(3000, 4000), request_budget=1)
        await history.record_capture(
            other,
            "BTCUSDT",
            start_ms=0,
            end_ms=None,
            now_ms=4200,
            error="HistoryReconciliationError",
        )
        assert await cap.prepare_window(other, "BTCUSDT", 30_000) == Span(3000, 4000)
        snaps_b = h.StaticSnapshots([h.position("1", update_time=3500)])
        assert await _sched(
            cap, other, osync, snaps_b, 30_000, [3800, 3900, 6100, 6200], request_budget=1
        )
        other_origin = await repo.load_boundary(other, "BTCUSDT", kind="origin")
        assert other_origin is not None and other_origin.cutoff_ms == 3000

    async def test_corrective_g1_t3_dirty_survives_restart_and_same_frontier_noop_import(
        self, storage
    ):
        db, history, scope = storage
        flat, reader = h.position("0", update_time=9000), h.MutableFillReader()
        sync = HistorySynchronizer(reader, history, clock_ms=lambda: 10_100)
        cap, clocks, snaps = (
            h.capture_for(db, history, events=True),
            [9800, 9900, 12_100, 12_200],
            h.StaticSnapshots([flat]),
        )
        await sync.sync_fills(scope, "BTCUSDT", Window(9000, 10_000), request_budget=1)
        assert await _sched(cap, scope, sync, snaps, 20_000, clocks, request_budget=1)
        assert (await history.projection_state(scope, "BTCUSDT"))[1] is None

        reader.rows = [h.fill(9400, "BUY", "1", "100", "0"), h.fill(9600, "SELL", "1", "140", "40")]
        late = await sync.sync_fills(scope, "BTCUSDT", Window(9000, 10_000), request_budget=1)
        assert late.inserted_count == 2 and late.dirty_from_ms == 9400

        await db.close()
        await db.connect()
        history = type(history)(db)
        cap, sync = (
            h.capture_for(db, history, events=True),
            HistorySynchronizer(reader, history, clock_ms=lambda: 10_200),
        )
        assert await cap.prepare_window(scope, "BTCUSDT", 30_000) == Span(9000, 10_000)
        assert await _sched(cap, scope, sync, snaps, 30_000, clocks, request_budget=1)
        assert await history.projection_state(scope, "BTCUSDT") == (late.facts_revision, None)
        (closed,) = (await EpisodeRepository(db).list_closed(scope, symbol="BTCUSDT"))[0]
        assert closed.episode.closed_at == 9600 and closed.episode.realized_pnl_gross == D(40)
        assert (
            len(await db.fetchall("SELECT * FROM follower_episodes WHERE closed_at IS NULL")) == 0
        )
        assert await _sched(cap, scope, sync, snaps, 40_000, clocks, request_budget=1) is False

    async def test_prepare_returns_unclamped_import_hint(self, storage):
        db, history, scope = storage
        await h.commit_fills(history, scope, [], Window(0, 500_000_000))
        await h.commit_fills(history, scope, [], Window(500_000_000, 800_000_000))
        await history.record_capture(scope, "BTCUSDT", start_ms=0, end_ms=None, now_ms=1)
        cap = h.capture_for(db, history, events=True)
        assert await cap.prepare_window(scope, "BTCUSDT", 900_000_000) == Span(0, 800_000_000)

    async def test_run_scheduled_publishes_and_records_checkpoint(self, storage):
        db, history, scope = storage
        win = Window(0, 1000)
        await h.commit_fills(history, scope, [h.fill(60, "BUY", "1")], win)
        cap, sync = (
            h.capture_for(db, history, events=True),
            HistorySynchronizer(_reader(window=win), history),
        )
        snaps, clocks = h.StaticSnapshots([h.position()], account_id="a"), [0, 500, 4000, 4100]
        assert await _sched(cap, scope, sync, snaps, 10000, clocks) is True
        st = await history.capture_state(scope, "BTCUSDT")
        assert (st["cap_start_ms"], st["cap_end_ms"], st["last_error"]) == (0, 1000, None)
        assert (await EventRepository(db).list_owned(scope))[0].event.notify_eligible is True
        assert await _sched(cap, scope, sync, snaps, 20000, clocks) is False

    async def test_run_scheduled_skips_without_coverage_leaving_no_trace(self, storage):
        db, history, scope = storage
        cap, sync = (
            h.capture_for(db, history, events=True),
            HistorySynchronizer(AsyncMock(), history),
        )
        snaps = h.StaticSnapshots([h.position()], account_id="a")
        assert await _sched(cap, scope, sync, snaps, 10000) is False
        assert await history.capture_state(scope, "BTCUSDT") is None

    async def test_run_scheduled_deferral_records_error_and_raises(self, storage):
        db, history, scope = storage
        win = Window(0, 1000)
        await h.commit_fills(history, scope, [h.fill(60, "BUY", "2")], win)

        class MovingSnapshots:
            calls = 0

            async def position_risk(self, account_id, symbol):
                self.calls += 1
                return [h.position("2" if self.calls == 1 else "5")]

        cap, sync = (
            h.capture_for(db, history, events=True),
            HistorySynchronizer(_reader(window=win), history),
        )
        with pytest.raises(HistoryReconciliationError, match="position changed"):
            await _sched(cap, scope, sync, MovingSnapshots(), 10000, [0, 500, 4000, 4100])
        st = await history.capture_state(scope, "BTCUSDT")
        assert (st["cap_start_ms"], st["cap_end_ms"], st["last_error"]) == (
            0,
            None,
            "HistoryReconciliationError",
        )

    @pytest.mark.parametrize(
        ("fills", "qty", "expected_source"),
        [
            ([h.fill(60, "BUY", "1")], "1", "copy"),
            ([h.fill(60, "BUY", "1"), h.fill(61, "BUY", "1")], "2", "unknown"),
        ],
        ids=["linked_copy", "partially_linked_unknown"],
    )
    async def test_fill_linkage_determines_episode_source(
        self, storage, fills, qty, expected_source
    ):
        db, history, scope = storage
        await h.link_order(db, history, scope, 60, "ct-x")
        await h.commit_fills(history, scope, fills)
        cap = h.capture_for(db, history, events=True, commands=True)
        (stored,) = await h.pub_reconciled(cap, scope, h.position(qty), recorded_at=5000)
        assert stored.episode.source == expected_source

    async def test_confirmed_stop_observation_emits_protection_set(self, storage):
        db, history, scope = storage
        payload = {"symbol": "BTCUSDT", "stopPrice": "61900"}
        await h.link_order(
            db, history, scope, 70, "ct-stop-1", kind="PLACE_STOP", payload=payload, observed_at=60
        )
        await h.commit_fills(history, scope, [h.fill(60, "BUY", "1")])
        await h.pub_reconciled(
            h.capture_for(db, history, events=True, commands=True), scope, recorded_at=5000
        )
        rows = await EventRepository(db).list_owned(scope)
        assert [r.event.kind for r in rows] == ["POSITION_OPENED", "PROTECTION_SET"]
        prot = rows[1].event
        assert prot.trade_ref is None and prot.occurred_at == 60
        cmd = await db.fetchone(
            "SELECT created_at FROM execution_commands WHERE command_key='cmd-ct-stop-1'"
        )
        assert prot.facts == {
            "symbol": "BTCUSDT",
            "slot": "stop",
            "new_price": "61900",
            "leg": "BOTH",
            "command_key": "cmd-ct-stop-1",
            "command_created_at": cmd["created_at"],
            "time_source": "observation",
        }
