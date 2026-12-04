from __future__ import annotations

from dataclasses import replace
from decimal import Decimal as D

import pytest

from copytradeaster.domain.models import PosSide
from copytradeaster.history.projection import HistoryProjection
from copytradeaster.history.reader import Window
from copytradeaster.history.reconcile import HistoryReconciliationError
from copytradeaster.storage.episodes import EpisodeRepository, EpisodeRevisionConflict
from copytradeaster.storage.events import EventRepository
from tests.unit.history import conftest as h


async def _pub_win(proj, scope, ending, *, window=h.W0, **kw):
    return await proj.publish_window(
        scope, "BTCUSDT", window, seeds=dict(h.ZERO_SEED), ending={PosSide.BOTH: ending}, **kw
    )


class TestEpisodes:
    async def test_ref_and_episode_survive_restart_without_revision_churn(self, storage):
        db, _, scope = storage
        repo = EpisodeRepository(db)
        stored = await h.create_episode(repo, scope)
        await db.close()
        await db.connect()
        ref = stored.episode.public_ref
        assert await repo.reserve_ref(scope, "BTCUSDT", PosSide.BOTH, "fill-1") == ref
        assert await repo.get(scope, ref) == stored
        assert await repo.save(scope, stored.episode, expected_revision=1) == stored

    async def test_stale_projection_cannot_overwrite_new_revision(self, storage):
        db, _, scope = storage
        repo = EpisodeRepository(db)
        stored = await h.create_episode(repo, scope)
        ep = replace(stored.episode, source="external")
        updated = await repo.save(scope, ep, expected_revision=1)
        assert updated.revision == 2
        with pytest.raises(EpisodeRevisionConflict):
            await repo.save(scope, stored.episode, expected_revision=1)
        assert await repo.get(scope, stored.episode.public_ref) == updated

    async def test_reference_cannot_cross_account_or_environment(self, storage):
        db, _, scope = storage
        repo = EpisodeRepository(db)
        stored = await h.create_episode(repo, scope)
        for foreign in (replace(scope, account_id="b"), replace(scope, environment="mainnet")):
            assert await repo.get(foreign, stored.episode.public_ref) is None
            with pytest.raises(ValueError, match="scope"):
                await repo.save(foreign, stored.episode, expected_revision=1)

    async def test_alias_merges_preserve_all_old_links_without_chains(self, storage):
        db, _, scope = storage
        repo = EpisodeRepository(db)
        a, b, c = [await h.create_episode(repo, scope, str(n)) for n in range(3)]
        await repo.merge_ref(scope, a.episode.public_ref, b.episode.public_ref)
        await repo.merge_ref(scope, b.episode.public_ref, c.episode.public_ref)
        assert await repo.reserve_ref(scope, "BTCUSDT", PosSide.BOTH, "0") == c.episode.public_ref
        for old in (a, b, c):
            assert await repo.get(scope, old.episode.public_ref) == c
        with pytest.raises(ValueError):
            await repo.merge_ref(scope, c.episode.public_ref, a.episode.public_ref)
        with pytest.raises(ValueError, match="superseded"):
            await repo.save(scope, a.episode, expected_revision=0)

    async def test_cross_account_alias_fails_without_erasing_source(self, storage):
        db, _, scope = storage
        repo = EpisodeRepository(db)
        a = await h.create_episode(repo, scope)
        b = await h.create_episode(repo, replace(scope, account_id="b"))
        with pytest.raises(ValueError, match="scope"):
            await repo.merge_ref(scope, a.episode.public_ref, b.episode.public_ref)
        assert await repo.get(scope, a.episode.public_ref) == a

    async def test_multi_episode_publication_rolls_back_if_last_revision_conflicts(self, storage):
        db, _, scope = storage
        repo = EpisodeRepository(db)
        a, b = [await h.create_episode(repo, scope, str(n)) for n in range(2)]
        revs = {a.episode.public_ref: 1, b.episode.public_ref: 0}
        with pytest.raises(EpisodeRevisionConflict):
            await repo.publish(
                scope, "BTCUSDT", [replace(a.episode, source="external"), b.episode], revs
            )
        assert await repo.get(scope, a.episode.public_ref) == a

    async def test_durable_fills_project_and_republish_same_episode_ref(self, storage):
        db, history, scope = storage
        win = Window(0, 2)
        rows = [h.fill(1, "BUY", "2"), h.fill(2, "SELL", "1", "110", "10")]
        await h.commit_fills(history, scope, rows, win)
        repo = EpisodeRepository(db)
        proj = HistoryProjection(history, repo)
        first = await _pub_win(proj, scope, D(1), window=win)
        assert await _pub_win(proj, scope, D(1), window=win) == first
        assert first[0].episode.realized_pnl_gross == D(10)
        with pytest.raises(HistoryReconciliationError):
            await _pub_win(proj, scope, D(0), window=win)
        assert await repo.get(scope, first[0].episode.public_ref) == first[0]

    async def test_corrective_g1_t4_publication_rejects_facts_revision_race(
        self, storage, monkeypatch
    ):
        db, history, scope = storage
        buy, sell = h.fill(40, "BUY", "1"), h.fill(60, "SELL", "1", "140", "40")
        await h.commit_fills(history, scope, [buy], checked_at=101)
        repo, events = EpisodeRepository(db), EventRepository(db)
        proj, orig, raced = HistoryProjection(history, repo, events), repo.publish, False

        async def publish_after_new_fact(*a, **kw):
            nonlocal raced
            if not raced:
                raced = True
                await h.commit_fills(history, scope, [buy, sell], checked_at=102)
            return await orig(*a, **kw)

        monkeypatch.setattr(repo, "publish", publish_after_new_fact)
        with pytest.raises(EpisodeRevisionConflict, match="history facts revision changed"):
            await _pub_win(proj, scope, D(1), recorded_at=5000)
        for t in ("follower_episodes", "user_activity_events", "history_projection_boundaries"):
            assert await db.fetchall(f"SELECT * FROM {t}") == []
        rev, dirty = await history.projection_state(scope, "BTCUSDT")
        assert rev == 2 and dirty is not None

        monkeypatch.setattr(repo, "publish", orig)
        (stored,) = await _pub_win(proj, scope, D(0), recorded_at=6000)
        assert stored.episode.closed_at == 60 and stored.episode.realized_pnl_gross == D(40)
        assert (await history.projection_state(scope, "BTCUSDT"))[1] is None

    async def test_corrective_g1_t4_publication_failure_rolls_back_all_visible_state(
        self, storage, monkeypatch
    ):
        db, history, scope = storage
        rows = [h.fill(40, "BUY", "1"), h.fill(60, "SELL", "1", "140", "40")]
        await h.commit_fills(history, scope, rows, checked_at=101)
        repo, events = EpisodeRepository(db), EventRepository(db)
        proj, orig = HistoryProjection(history, repo, events), repo._store_boundary

        async def fail_boundary(*_a, **_kw):
            raise RuntimeError("publication fault")

        monkeypatch.setattr(repo, "_store_boundary", fail_boundary)
        with pytest.raises(RuntimeError, match="publication fault"):
            await _pub_win(proj, scope, D(0), recorded_at=5000)
        tables = (
            "follower_episodes",
            "follower_episode_allocations",
            "user_activity_events",
            "history_projection_boundaries",
        )
        for t in tables:
            assert await db.fetchall(f"SELECT * FROM {t}") == []
        assert (await history.projection_state(scope, "BTCUSDT"))[1] is not None

        monkeypatch.setattr(repo, "_store_boundary", orig)
        (stored,) = await _pub_win(proj, scope, D(0), recorded_at=6000)
        assert stored.episode.closed_at == 60 and len(await events.list_owned(scope)) == 2
        assert (await history.projection_state(scope, "BTCUSDT"))[1] is None
