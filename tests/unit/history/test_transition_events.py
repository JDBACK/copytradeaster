from __future__ import annotations

from decimal import Decimal as D
from decimal import localcontext

from copytradeaster.domain.models import PosSide
from copytradeaster.history.models import PositionSeed
from copytradeaster.history.projection import HistoryProjection
from copytradeaster.storage.database import MIGRATIONS, Database
from copytradeaster.storage.episodes import EpisodeRepository
from copytradeaster.storage.events import EventRepository
from copytradeaster.storage.history import HistoryRepository
from tests.unit.history import conftest as h

SOURCES = {1: "copy", 2: "copy", 3: "copy", 4: "copy"}


def _kw(cutoff, ending, version, recorded_at=10):
    return {
        "replay_start_ms": 0,
        "cutoff_ms": cutoff,
        "seeds": dict(h.ZERO_SEED),
        "ending": {PosSide.BOTH: ending},
        "coverage_revision": 1,
        "boundary_version": version,
        "origin": (0, dict(h.ZERO_SEED)),
        "order_sources": dict(SOURCES),
        "recorded_at": recorded_at,
        "notify_eligible": True,
    }


def _proj(db, history):
    return HistoryProjection(history, EpisodeRepository(db), EventRepository(db))


def _stream(rows):
    return [(r.event.kind, r.event.dedup_key, r.event.facts, r.event.notify_eligible) for r in rows]


class TestTransitionEvents:
    async def test_batch_and_four_sequential_publications_agree(self, storage, tmp_path):
        db, history, scope = storage
        await h.commit_fills(history, scope, h.repro_rows(), checked_at=5)
        seq_proj = _proj(db, history)
        for pos, (tid, end) in enumerate(zip((1, 2, 3, 4), (D(2), D(3), D(2), D(0)), strict=True)):
            kw = _kw(tid, end, None if pos == 0 else pos)
            await seq_proj.publish_projection(scope, "BTCUSDT", **kw)
        seq_rows = await EventRepository(db).list_owned(scope)

        async with h.open_history_db(tmp_path, "batch.sqlite3", "a") as bdb:
            bh = HistoryRepository(bdb)
            await h.commit_fills(bh, scope, h.repro_rows(), checked_at=5)
            await _proj(bdb, bh).publish_projection(scope, "BTCUSDT", **_kw(4, D(0), None))
            batch_rows = await EventRepository(bdb).list_owned(scope)

        assert [r.event.kind for r in seq_rows] == h.FOUR_KINDS
        assert _stream(seq_rows) == _stream(batch_rows)
        opened, inc, red, closed = (r.event for r in seq_rows)
        assert (opened.facts["entry_qty"], opened.facts["entry_price"]) == ("2", "100")
        assert (inc.facts["added_qty"], inc.facts["price"]) == ("1", "130")
        assert red.facts["realized_gross"] == "10" and red.facts["remaining_qty"] == "2"
        assert closed.facts["entry_qty"] == "3" and closed.facts["realized_gross"] == "70"
        assert all(ev.notify_eligible for ev in (opened, inc, red, closed))

    async def test_republish_after_costs_finalization_emits_nothing_new(self, storage):
        db, history, scope = storage
        await h.commit_fills(history, scope, h.repro_rows(), checked_at=5)
        pub = _proj(db, history)
        await pub.publish_projection(scope, "BTCUSDT", **_kw(4, D(0), None))
        before = await EventRepository(db).list_owned(scope)
        assert len(before) == 4
        await pub.publish_projection(scope, "BTCUSDT", **_kw(4, D(0), 1))
        assert _stream(await EventRepository(db).list_owned(scope)) == _stream(before)

    async def test_week_old_fill_at_fresh_frontier_does_not_push(self, storage):
        db, history, scope = storage
        await h.commit_fills(history, scope, h.repro_rows(), checked_at=5)
        kw = _kw(4, D(0), None, recorded_at=8 * h.DAY)
        await _proj(db, history).publish_projection(scope, "BTCUSDT", **kw)
        rows = await EventRepository(db).list_owned(scope)
        assert [r.event.kind for r in rows] == h.FOUR_KINDS
        assert [r.event.notify_eligible for r in rows] == [False] * 4

    async def test_legacy_upgrade_republishes_and_links_correction_once(self, storage):
        db, history, scope = storage
        await h.commit_fills(history, scope, h.repro_rows(), checked_at=5)
        episodes, events = EpisodeRepository(db), EventRepository(db)
        silent = HistoryProjection(history, episodes, None)
        (stored,) = await silent.publish_projection(
            scope, "BTCUSDT", **_kw(4, D(0), None, recorded_at=6)
        )
        ref = stored.episode.public_ref
        await events.record(
            scope,
            kind="POSITION_OPENED",
            trade_ref=ref,
            occurred_at=1,
            recorded_at=6,
            facts={"symbol": "BTCUSDT"},
            dedup_key=f"evt:open:{ref}",
            notify_eligible=True,
        )
        assert [r.event.dedup_key for r in await events.list_owned(scope)] == [f"evt:open:{ref}"]

        await _proj(db, history).publish_projection(
            scope, "BTCUSDT", **_kw(4, D(0), 1, recorded_at=7)
        )
        rows = await events.list_owned(scope)
        assert [r.event.kind for r in rows] == [
            "POSITION_OPENED",
            *h.FOUR_KINDS,
            "HISTORY_CORRECTED",
        ]
        assert (rows[1].event.facts["entry_qty"], rows[1].event.facts["entry_price"]) == (
            "2",
            "100",
        )
        corr = rows[-1].event
        assert corr.trade_ref == ref and corr.notify_eligible is False
        assert corr.dedup_key == f"hist1:corrected:a:testnet:BTCUSDT:{ref}"
        assert rows[0].event.dedup_key == f"evt:open:{ref}"

        await _proj(db, history).publish_projection(
            scope, "BTCUSDT", **_kw(4, D(0), 2, recorded_at=8)
        )
        assert len(await events.list_owned(scope)) == len(rows)

    async def test_flip_exit_carries_pro_rata_closed_share(self):
        res = h.project_tx([h.fill(1, "BUY", "2"), h.fill(2, "SELL", "3", "110", "20")])
        closing = next(t for t in res.transitions if t.role == "exit")
        assert closing.qty == D(2) and closing.remainder == D(0)
        with localcontext() as ctx:
            ctx.prec = 80
            assert closing.closed_gross == D(20) * D(2) / D(3)
        opening = next(t for t in res.transitions if t.role == "entry" and t.qty == 1)
        assert opening.closed_gross == D(0) and opening.remainder == D(1)

    async def test_unknown_and_empty_projections_yield_no_transitions(self):
        assert h.project_tx([], {PosSide.BOTH: PositionSeed(D(2), "placeholder")}).transitions == ()
        unk = {PosSide.BOTH: PositionSeed(None, "unknown-position")}
        assert h.project_tx([h.fill(1, "BUY", "2")], unk).transitions == ()

    async def test_pre56_database_upgrades_with_facts_preserved(self, tmp_path):
        async with Database(tmp_path / "pre56.sqlite3") as db:
            assert db.conn is not None
            await db.conn.execute(MIGRATIONS[0])
            await db.conn.commit()
            for v in range(1, 56):
                await db.conn.execute("BEGIN")
                await db.conn.execute(MIGRATIONS[v])
                await db.conn.execute("INSERT INTO schema_migrations(version) VALUES (?)", (v,))
                await db.conn.commit()
            await db.execute_write(
                "INSERT INTO accounts(id,role,label,user_address) VALUES ('a','follower','a','a')"
            )
            sql = (
                "INSERT INTO user_activity_events(event_ref,account_id,environment,trade_ref,"
                "kind,occurred_at,recorded_at,facts,dedup_key,notify_eligible)"
                " VALUES (?,?,?,?,?,?,?,?,?,?)"
            )
            r1 = ("e1", "a", "testnet", "r1", "POSITION_OPENED", 1, 2, "{}", "evt:open:r1", 1)
            r2 = ("e2", "a", "testnet", "r1", "HISTORY_CORRECTED", 1, 3, "{}", "k2", 0)
            await db.execute_write(sql, r1)
            assert await db.migrate() == len(MIGRATIONS) - 56
            rows = await db.fetchall("SELECT kind,dedup_key FROM user_activity_events")
            assert [(r["kind"], r["dedup_key"]) for r in rows] == [
                ("POSITION_OPENED", "evt:open:r1")
            ]
            await db.execute_write(sql, r2)
            assert await db.migrate() == 0
