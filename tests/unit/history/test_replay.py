from __future__ import annotations

from dataclasses import replace
from decimal import Decimal as D
from unittest.mock import AsyncMock

import pytest

from copytradeaster.domain.models import PosSide
from copytradeaster.history.models import ProjectionBoundary
from copytradeaster.history.projection import HistoryProjection
from copytradeaster.history.reader import Window, WindowRead
from copytradeaster.history.reconcile import HistoryReconciliationError
from copytradeaster.history.replay import choose_replay_range
from copytradeaster.history.sync import HistorySynchronizer
from copytradeaster.storage.episodes import EpisodeRepository
from copytradeaster.storage.events import EventRepository
from copytradeaster.storage.history import HistoryRepository, HistoryScope
from tests.unit.history import conftest as h

ROUND_TRIP = [h.fill(10, "BUY", "2"), h.fill(60, "SELL", "2", "110", "20")]
INCR_ROWS = [
    h.fill(10_000, "BUY", "2", "100", "0"),
    h.fill(11_000, "BUY", "1", "130", "0"),
    h.fill(12_000, "SELL", "1", "140", "10"),
    h.fill(13_000, "SELL", "2", "140", "60"),
]


def _pb(cutoff=100, version=2):
    return ProjectionBoundary("a", "testnet", "BTCUSDT", cutoff, "settled", (), 1, version)


async def _flat_rt(db, history, scope, *, events=False, recorded_at=5000):
    await h.commit_fills(history, scope, ROUND_TRIP)
    flat, cap = h.position("0"), h.capture_for(db, history, events=events)
    (stored,) = await h.pub_reconciled(cap, scope, flat, recorded_at=recorded_at)
    return cap, flat, stored


async def _stage(cap, sync, reader, history, scope, rows, cutoff, qty):
    reader.rows = list(rows)
    await sync.sync_fills(scope, "BTCUSDT", Window(9000, cutoff), request_budget=1)
    snaps = h.StaticSnapshots([h.position(str(qty), update_time=rows[-1].time if rows else 9000)])
    clocks = h.manual_clock([cutoff - 200, cutoff - 100, cutoff + 2100, cutoff + 2200])
    ok = await cap.run_scheduled(
        scope,
        "BTCUSDT",
        snapshots=snaps,
        synchronizer=sync,
        now_ms=cutoff + 10_000,
        request_budget=1,
        clock_ms=clocks,
    )
    assert ok
    repo = EpisodeRepository(history._db)
    opens = await repo.list_open(scope, symbol="BTCUSDT")
    return opens[0] if opens else (await repo.list_closed(scope, symbol="BTCUSDT"))[0][0]


class TestReplay:
    @pytest.mark.parametrize(
        ("latest", "origin", "delta", "fallback", "expected"),
        [
            (None, None, h.make_delta(), 50, (50, False)),
            (_pb(100), _pb(0, 1), h.make_delta(), 0, (101, False)),
            (_pb(100), _pb(0, 1), h.make_delta(40), 50, (0, True)),
            (_pb(100), _pb(0, 1), h.make_delta(cov=70), 50, (0, True)),
            (_pb(100), _pb(0, 1), h.make_delta(cov=150), 50, (101, False)),
        ],
        ids=[
            "first_run",
            "resume_after_cutoff",
            "late_fact",
            "late_coverage",
            "growth_past_frontier",
        ],
    )
    def test_choose_replay_range(self, latest, origin, delta, fallback, expected):
        d = choose_replay_range(
            latest=latest, origin=origin, delta=delta, fallback_start_ms=fallback
        )
        assert (d.start_ms, d.from_origin) == expected

    async def test_open_frontier_replays_from_origin_without_rederiving_seed(self, storage):
        db, history, scope = storage
        repo, cap = EpisodeRepository(db), h.capture_for(db, history)
        await h.commit_fills(history, scope, [h.fill(60, "BUY", "2")])
        (first,) = await h.pub_reconciled(cap, scope, h.position("5"))
        origin = await repo.load_boundary(scope, "BTCUSDT", kind="origin")
        assert origin is not None and origin.mode == "partial"
        seed = origin.seed_map()[PosSide.BOTH]
        assert seed.quantity == D(3) and seed.public_ref == first.episode.public_ref
        refs_before = len(await db.fetchall("SELECT * FROM follower_episode_refs"))

        win2 = Window(0, 200)
        await h.commit_fills(
            history, scope, [h.fill(60, "BUY", "2"), h.fill(160, "BUY", "1", "130")], win2
        )
        held2 = h.position("6", update_time=160)
        (second,) = await h.pub_reconciled(
            cap, scope, held2, window=win2, after=h.boundary(held2, 2300, 2400), cutoff=200
        )
        assert second.episode.public_ref == first.episode.public_ref
        assert second.episode.quality == "partial_history"
        assert second.episode.remaining_qty == D(6) and second.episode.entry_qty == D(3)
        assert len(await db.fetchall("SELECT * FROM follower_episode_refs")) == refs_before

    async def test_incremental_open_increase_partial_close_keeps_one_ref_and_full_basis(
        self, storage
    ):
        db, history, scope = storage
        reader = h.MutableFillReader()
        sync = HistorySynchronizer(reader, history, clock_ms=lambda: 50_000)
        cap = h.capture_for(db, history, events=True)

        first = await _stage(cap, sync, reader, history, scope, INCR_ROWS[:1], 10_000, D(2))
        ref = first.episode.public_ref
        assert first.episode.entry_qty == D(2) and first.episode.average_entry == D(100)

        inc = await _stage(cap, sync, reader, history, scope, INCR_ROWS[:2], 11_000, D(3))
        assert inc.episode.public_ref == ref and inc.episode.entry_qty == D(3)
        assert inc.episode.average_entry == D(110)

        part = await _stage(cap, sync, reader, history, scope, INCR_ROWS[:3], 12_000, D(2))
        assert part.episode.public_ref == ref and part.episode.remaining_qty == D(2)
        assert part.episode.exit_qty == D(1)

        final = await _stage(cap, sync, reader, history, scope, INCR_ROWS, 13_000, D(0))
        ep = final.episode
        assert ep.public_ref == ref and ep.closed_at == 13_000 and ep.remaining_qty == D(0)
        assert ep.entry_qty == D(3) and ep.average_entry == D(110)
        assert ep.exit_qty == D(3) and ep.average_exit == D(140) and ep.realized_pnl_gross == D(70)
        assert [a.role for a in ep.allocations] == ["entry", "entry", "exit", "exit"]
        assert len(await db.fetchall("SELECT * FROM follower_episodes")) == 1
        assert await EpisodeRepository(db).list_open(scope, symbol="BTCUSDT") == []
        assert len(await db.fetchall("SELECT * FROM follower_episode_allocations")) == 4
        assert [r.event.kind for r in await EventRepository(db).list_owned(scope)] == h.FOUR_KINDS

    async def test_incremental_open_episode_ref_survives_restart_and_matches_batch(
        self, storage, tmp_path
    ):
        db, history, scope = storage
        reader = h.MutableFillReader()
        sync = HistorySynchronizer(reader, history, clock_ms=lambda: 50_000)
        cap = h.capture_for(db, history, events=True)
        first = await _stage(cap, sync, reader, history, scope, INCR_ROWS[:1], 10_000, D(2))
        second = await _stage(cap, sync, reader, history, scope, INCR_ROWS[:2], 11_000, D(3))
        assert second.episode.public_ref == first.episode.public_ref

        await db.close()
        await db.connect()
        history = HistoryRepository(db)
        sync, cap = (
            HistorySynchronizer(reader, history, clock_ms=lambda: 50_000),
            h.capture_for(db, history, events=True),
        )
        part = await _stage(cap, sync, reader, history, scope, INCR_ROWS[:3], 12_000, D(2))
        final = await _stage(cap, sync, reader, history, scope, INCR_ROWS, 13_000, D(0))
        assert part.episode.public_ref == final.episode.public_ref == first.episode.public_ref
        ev_before = await EventRepository(db).list_owned(scope)
        alloc_before = await db.fetchall("SELECT * FROM follower_episode_allocations")
        snaps = h.StaticSnapshots([h.position("0", update_time=13_000)])
        res = await cap.run_scheduled(
            scope, "BTCUSDT", snapshots=snaps, synchronizer=sync, now_ms=40_000, request_budget=1
        )
        assert res is False and await EventRepository(db).list_owned(scope) == ev_before
        assert await db.fetchall("SELECT * FROM follower_episode_allocations") == alloc_before

        async with h.open_history_db(tmp_path, "history-batch.sqlite3", "batch") as bdb:
            bs, bh, be = (
                HistoryScope("batch", "testnet"),
                HistoryRepository(bdb),
                EventRepository(bdb),
            )
            full = Window(9000, 13_000)
            await h.commit_fills(bh, bs, INCR_ROWS, full, checked_at=50_000)
            proj = HistoryProjection(bh, EpisodeRepository(bdb), be)
            (batch,) = await proj.publish_window(
                bs,
                "BTCUSDT",
                full,
                seeds=dict(h.ZERO_SEED),
                ending={PosSide.BOTH: D(0)},
                recorded_at=60_000,
            )
            assert replace(batch.episode, public_ref=final.episode.public_ref) == final.episode
            b_rows = await be.list_owned(bs)
            assert [(r.event.kind, r.event.occurred_at, r.event.facts) for r in b_rows] == [
                (r.event.kind, r.event.occurred_at, r.event.facts) for r in ev_before
            ]

    async def test_rolling_window_keeps_single_episode(self, storage):
        db, history, scope = storage
        cap, flat, first = await _flat_rt(db, history, scope, events=True)
        assert first.episode.realized_pnl_gross == D(20)
        (second,) = await h.pub_reconciled(
            cap, scope, flat, window=Window(50, 100), recorded_at=5000
        )
        assert second.episode.public_ref == first.episode.public_ref
        assert len(await db.fetchall("SELECT * FROM follower_episodes")) == 1
        assert [r.event.kind for r in await EventRepository(db).list_owned(scope)] == [
            "POSITION_OPENED",
            "POSITION_CLOSED",
        ]

    async def test_passage_past_cutoff_extends_boundary_without_rewrite(self, storage):
        db, history, scope = storage
        cap, flat, first = await _flat_rt(db, history, scope, recorded_at=None)
        await h.commit_fills(history, scope, [], Window(100, 200))
        assert await h.pub_reconciled(cap, scope, flat, window=Window(100, 200)) == ()
        repo = EpisodeRepository(db)
        assert (await repo.load_boundary(scope, "BTCUSDT")).cutoff_ms == 200
        assert (await repo.get(scope, first.episode.public_ref)).episode == first.episode

    async def test_late_fill_replays_from_origin_without_duplicate(self, storage):
        db, history, scope = storage
        await h.commit_fills(history, scope, [h.fill(60, "BUY", "1")])
        cap = h.capture_for(db, history)
        (first,) = await h.pub_reconciled(cap, scope, h.position("1"), recorded_at=5000)
        assert first.episode.opened_at == 60 and first.episode.quality == "complete"
        late = await h.commit_fills(
            history, scope, [h.fill(40, "BUY", "1"), h.fill(60, "BUY", "1")], checked_at=4
        )
        assert late.changed_from_ms == 40 and late.inserted_count == 1
        (second,) = await h.pub_reconciled(
            cap, scope, h.position("2"), recorded_at=6000, delta=late
        )
        assert second.episode.entry_qty == D(2) and second.episode.remaining_qty == D(2)
        assert (
            second.episode.opened_at == 40
            and len(await db.fetchall("SELECT * FROM follower_episodes")) == 1
        )
        repo = EpisodeRepository(db)
        res = await repo.get_resolution(scope, first.episode.public_ref)
        assert res.kind == "alias" and res.targets == (second.episode.public_ref,)
        assert await repo.get(scope, first.episode.public_ref) == await repo.get(
            scope, second.episode.public_ref
        )

    async def test_repeat_import_reports_no_change(self, storage):
        _, history, scope = storage
        rows = [h.fill(60, "BUY", "1")]
        first = await h.commit_fills(history, scope, rows, checked_at=3)
        assert (first.inserted_count, first.coverage_changed) == (1, True)
        second = await h.commit_fills(history, scope, rows, checked_at=4)
        assert second.inserted_count == 0 and second.coverage_changed is False
        assert second.changed_from_ms is None and second.facts_revision == first.facts_revision

    async def test_rebuild_silently_corrects_legacy_duplicate(self, storage):
        db, history, scope = storage
        _, _, first = await _flat_rt(db, history, scope, events=True)
        repo, events = EpisodeRepository(db), EventRepository(db)
        dup_ref = await repo.reserve_ref(scope, "BTCUSDT", PosSide.BOTH, "legacy:dup")
        await repo.save(scope, replace(first.episode, public_ref=dup_ref), expected_revision=0)
        assert len(await db.fetchall("SELECT * FROM follower_episodes")) == 2
        before_events = len(await events.list_owned(scope))
        proj = HistoryProjection(history, repo, events)
        fresh = await proj.rebuild_scope(
            scope, "BTCUSDT", ending={PosSide.BOTH: D(0)}, recorded_at=6000
        )
        assert [s.episode.public_ref for s in fresh] == [first.episode.public_ref]
        assert len(await db.fetchall("SELECT * FROM follower_episodes")) == 1
        res = await repo.get_resolution(scope, dup_ref)
        assert res.kind == "alias" and res.targets == (first.episode.public_ref,)
        assert len(await events.list_owned(scope)) == before_events

    async def test_rebuild_requires_accepted_origin(self, storage):
        db, history, scope = storage
        proj = HistoryProjection(history, EpisodeRepository(db))
        with pytest.raises(HistoryReconciliationError, match="accepted origin"):
            await proj.rebuild_scope(
                scope, "BTCUSDT", ending={PosSide.BOTH: D(0)}, recorded_at=6000
            )

    async def test_ambiguous_duplicate_records_split_and_keeps_row(self, storage):
        db, history, scope = storage
        _, _, first = await _flat_rt(db, history, scope)
        repo = EpisodeRepository(db)
        stray_ref = await repo.reserve_ref(scope, "BTCUSDT", PosSide.BOTH, "legacy:stray")
        unknown = replace(first.episode.allocations[0], trade_id=9999)
        allocs = (unknown,) + first.episode.allocations[1:]
        await repo.save(
            scope,
            replace(first.episode, public_ref=stray_ref, allocations=allocs),
            expected_revision=0,
        )
        proj = HistoryProjection(history, repo)
        fresh = await proj.rebuild_scope(
            scope, "BTCUSDT", ending={PosSide.BOTH: D(0)}, recorded_at=6000
        )
        assert [s.episode.public_ref for s in fresh] == [first.episode.public_ref]
        assert len(await db.fetchall("SELECT * FROM follower_episodes")) == 2
        res = await repo.get_resolution(scope, stray_ref)
        assert res.kind == "split" and res.targets == () and res.reason

    async def test_recapture_after_frontier_growth_returns_stored_episode(self, storage):
        db, history, scope = storage
        cap, flat, first = await _flat_rt(db, history, scope)
        await h.commit_fills(history, scope, [], Window(100, 200))
        reader = AsyncMock()
        reader.fills.side_effect = lambda _a, _s, w, request_budget=8: WindowRead(
            (), (w,), (), (), 1
        )
        clocks = [0, 100, 2200, 2300]
        snaps, sync = (
            h.StaticSnapshots([flat], account_id="a"),
            HistorySynchronizer(reader, history),
        )
        stored, pub = await cap.capture_and_publish(
            scope,
            "BTCUSDT",
            h.W0,
            snapshots=snaps,
            synchronizer=sync,
            clock_ms=lambda: clocks.pop(0) if clocks else 2300,
        )
        assert pub.end == 200 and [s.episode.public_ref for s in stored] == [
            first.episode.public_ref
        ]
