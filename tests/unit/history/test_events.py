from __future__ import annotations

import asyncio

import pytest

from copytradeaster.storage.events import EventRepository
from copytradeaster.storage.history import HistoryScope


def facts(**updates):
    return {"symbol": "BTCUSDT", "qty": "1", "price": "100", **updates}


async def record(repo, scope, **updates):
    base = {
        "kind": "POSITION_OPENED",
        "occurred_at": 60,
        "recorded_at": 70,
        "facts": facts(),
        "dedup_key": "cmd:open:1",
    }
    return await repo.record(scope, **{**base, **updates})


class TestUserEvents:
    async def test_record_returns_opaque_ref_and_canonical_facts(self, storage):
        db, _, scope = storage
        stored = await record(EventRepository(db), scope)
        ev = stored.event
        assert stored.scope == scope and stored.seq == 1
        assert len(ev.event_ref) == 32 and ev.event_ref != "cmd:open:1"
        assert ev.facts == facts() and ev.trade_ref is None and ev.notify_eligible is False

    async def test_replay_with_same_dedup_key_returns_first_write(self, storage):
        db, _, scope = storage
        repo = EventRepository(db)
        first = await record(repo, scope)
        second = await record(
            repo,
            scope,
            kind="POSITION_CLOSED",
            occurred_at=90,
            recorded_at=95,
            facts=facts(qty="0"),
            dedup_key="cmd:open:1",
            trade_ref="other",
            notify_eligible=True,
        )
        assert second == first and len(await db.fetchall("SELECT * FROM user_activity_events")) == 1

    async def test_distinct_keys_store_separate_events_in_seq_order(self, storage):
        db, _, scope = storage
        repo = EventRepository(db)
        first = await record(repo, scope)
        second = await record(
            repo,
            scope,
            kind="POSITION_CLOSED",
            occurred_at=90,
            recorded_at=95,
            facts=facts(qty="0"),
            dedup_key="cmd:close:1",
            trade_ref="trade-1",
            notify_eligible=True,
        )
        assert second.seq == first.seq + 1
        assert second.event.trade_ref == "trade-1" and second.event.notify_eligible is True

    async def test_owned_reads_reject_foreign_scope(self, storage):
        db, _, scope = storage
        repo = EventRepository(db)
        ref = (await record(repo, scope)).event.event_ref
        assert await repo.get(HistoryScope("b", "testnet"), ref) is None
        assert await repo.get(HistoryScope("a", "mainnet"), ref) is None
        assert await repo.get(scope, "missing") is None
        assert await repo.list_owned(HistoryScope("b", "testnet")) == []
        assert await repo.list_by_trade(HistoryScope("b", "testnet"), "trade-1") == []

    async def test_feed_cursor_is_stable_and_bounded(self, storage):
        db, _, scope = storage
        repo = EventRepository(db)
        refs = [(await record(repo, scope, dedup_key=f"cmd:{i}")).event.event_ref for i in range(5)]
        page = await repo.list_owned(scope, after_seq=2, limit=2)
        assert [r.event.event_ref for r in page] == refs[2:4]
        late = await record(
            repo,
            scope,
            kind="POSITION_REDUCED",
            occurred_at=10,
            recorded_at=500,
            facts=facts(qty="0.5"),
            dedup_key="cmd:late",
        )
        assert late.seq == 6
        all_refs = [r.event.event_ref for r in await repo.list_owned(scope)]
        assert all_refs == [*refs, late.event.event_ref]
        for bad in ({"after_seq": -1}, {"limit": 0}, {"limit": 201}):
            with pytest.raises(ValueError):
                await repo.list_owned(scope, **bad)

    async def test_kind_filter_rejects_unknown(self, storage):
        db, _, scope = storage
        repo = EventRepository(db)
        await record(repo, scope)
        assert len(await repo.list_owned(scope, kinds=["POSITION_OPENED"])) == 1
        assert await repo.list_owned(scope, kinds=["POSITION_CLOSED"]) == []
        for bad in (["MARKET_CLOSE"], []):
            with pytest.raises(ValueError):
                await repo.list_owned(scope, kinds=bad)

    async def test_list_by_trade_links_detail_sequence(self, storage):
        db, _, scope = storage
        repo = EventRepository(db)
        await record(repo, scope)
        kw = {"kind": "POSITION_CLOSED", "dedup_key": "cmd:close:1", "trade_ref": "trade-1"}
        linked = await record(repo, scope, **kw)
        rows = await repo.list_by_trade(scope, "trade-1")
        assert [r.event.event_ref for r in rows] == [linked.event.event_ref]
        assert await repo.list_by_trade(scope, "trade-unknown") == []
        with pytest.raises(ValueError):
            await repo.list_by_trade(scope, "")

    async def test_validation_rejects_unsafe_or_malformed_input(self, storage):
        db, _, scope = storage
        repo = EventRepository(db)
        bad_list = (
            {"kind": "MARKET_CLOSE"},
            {"facts": {}},
            {"facts": {"qty": 1.5}},
            {"facts": {"qty": ["1"]}},
            {"occurred_at": -1},
            {"dedup_key": ""},
            {"trade_ref": ""},
        )
        for bad in bad_list:
            with pytest.raises(ValueError):
                await record(repo, scope, **bad)
        assert await db.fetchall("SELECT * FROM user_activity_events") == []

    async def test_events_survive_restart_without_ref_churn(self, storage):
        db, _, scope = storage
        stored = await record(EventRepository(db), scope)
        await db.close()
        await db.connect()
        assert await EventRepository(db).get(scope, stored.event.event_ref) == stored

    async def test_concurrent_replays_resolve_to_one_row(self, storage):
        db, _, scope = storage
        repo = EventRepository(db)
        first, second = await asyncio.gather(record(repo, scope), record(repo, scope))
        assert first == second and len(await db.fetchall("SELECT * FROM user_activity_events")) == 1
