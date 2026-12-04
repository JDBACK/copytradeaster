from __future__ import annotations

from dataclasses import replace
from decimal import Decimal as D

import pytest

from copytradeaster.domain.models import PosSide
from copytradeaster.history.projection import HistoryProjection
from copytradeaster.history.reader import Window
from copytradeaster.storage.episodes import EpisodeRepository, EpisodeRevisionConflict
from copytradeaster.storage.events import EventDraft, EventRepository
from tests.unit.history import conftest as h


def draft(ref, **updates):
    base = {
        "kind": "POSITION_OPENED",
        "trade_ref": ref,
        "occurred_at": 1,
        "recorded_at": 2,
        "facts": {"symbol": "BTCUSDT"},
        "dedup_key": f"evt:open:{ref}",
        "notify_eligible": True,
    }
    return EventDraft(**{**base, **updates})


class TestEpisodeEvents:
    async def test_publish_persists_episodes_and_events_together(self, storage):
        db, _, scope = storage
        repo, events = EpisodeRepository(db), EventRepository(db)
        stored = await h.create_episode(repo, scope)
        ref, ep = stored.episode.public_ref, replace(stored.episode, source="external")
        (saved,) = await repo.publish(scope, "BTCUSDT", [ep], {ref: 1}, events=[draft(ref)])
        assert saved.revision == 2
        (row,) = await events.list_owned(scope)
        assert row.event.trade_ref == ref and row.event.kind == "POSITION_OPENED"
        assert row.event.recorded_at == 2

    async def test_publish_conflict_rolls_back_events(self, storage):
        db, _, scope = storage
        repo, events = EpisodeRepository(db), EventRepository(db)
        stored = await h.create_episode(repo, scope)
        ref, ep = stored.episode.public_ref, replace(stored.episode, source="external")
        with pytest.raises(EpisodeRevisionConflict):
            await repo.publish(scope, "BTCUSDT", [ep], {ref: 0}, events=[draft(ref)])
        assert await repo.get(scope, ref) == stored and await events.list_owned(scope) == []

    async def test_publish_republish_dedups_events(self, storage):
        db, _, scope = storage
        repo, events = EpisodeRepository(db), EventRepository(db)
        stored = await h.create_episode(repo, scope)
        ref = stored.episode.public_ref
        first = await repo.publish(
            scope, "BTCUSDT", [stored.episode], {ref: 1}, events=[draft(ref)]
        )
        second = await repo.publish(
            scope, "BTCUSDT", [stored.episode], {ref: 1}, events=[draft(ref)]
        )
        assert first == second and len(await events.list_owned(scope)) == 1

    async def test_publish_invalid_draft_aborts_episode_write(self, storage):
        db, _, scope = storage
        repo, events = EpisodeRepository(db), EventRepository(db)
        ref = await repo.reserve_ref(scope, "BTCUSDT", PosSide.BOTH, "fresh")
        ep = replace(h.project([h.fill(2, "BUY", "1")])[0], public_ref=ref)
        bad = draft(ref, kind="MARKET_CLOSE")
        with pytest.raises(ValueError, match="unknown event kind"):
            await repo.publish(scope, "BTCUSDT", [ep], {ref: 0}, events=[bad])
        assert await repo.get(scope, ref) is None and await events.list_owned(scope) == []

    async def test_projection_emits_open_event_with_trade_link(self, storage):
        db, history, scope = storage
        win = Window(0, 2)
        await h.commit_fills(history, scope, [h.fill(1, "BUY", "2")], win)
        repo, events = EpisodeRepository(db), EventRepository(db)
        proj = HistoryProjection(history, repo, events)
        kw = {
            "seeds": dict(h.ZERO_SEED),
            "ending": {PosSide.BOTH: D(2)},
            "recorded_at": 10,
            "notify_eligible": True,
        }
        (stored,) = await proj.publish_window(scope, "BTCUSDT", win, **kw)
        (row,) = await events.list_owned(scope)
        assert (
            row.event.kind == "POSITION_OPENED" and row.event.trade_ref == stored.episode.public_ref
        )
        assert row.event.recorded_at == 10 and row.event.notify_eligible is True
        await proj.publish_window(scope, "BTCUSDT", win, **kw)
        assert len(await events.list_owned(scope)) == 1

    async def test_projection_without_recorded_at_refuses_emission(self, storage):
        db, history, scope = storage
        win = Window(0, 2)
        await h.commit_fills(history, scope, [h.fill(1, "BUY", "2")], win)
        repo, events = EpisodeRepository(db), EventRepository(db)
        proj = HistoryProjection(history, repo, events)
        with pytest.raises(ValueError, match="recorded_at"):
            await proj.publish_window(
                scope, "BTCUSDT", win, seeds=dict(h.ZERO_SEED), ending={PosSide.BOTH: D(2)}
            )
        assert await db.fetchall("SELECT * FROM follower_episodes") == []
        assert await events.list_owned(scope) == []
