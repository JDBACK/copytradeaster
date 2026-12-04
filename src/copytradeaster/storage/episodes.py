"""Owned episode persistence, lineage publication, and replay boundary storage."""

from __future__ import annotations

import json
import uuid
from collections.abc import Mapping, Sequence
from dataclasses import asdict
from decimal import Decimal

import aiosqlite

from copytradeaster.domain.models import PosSide
from copytradeaster.history.models import (
    Episode,
    PositionSeed,
    ProjectionBoundary,
    TradeResolutionDTO,
)
from copytradeaster.storage import episode_allocations as _ea
from copytradeaster.storage import sql_helpers as _sh
from copytradeaster.storage.events import EventDraft, EventRepository
from copytradeaster.storage.history import HistoryScope

AllocatedFill, EpisodeRevisionConflict = _ea.AllocatedFill, _ea.EpisodeRevisionConflict
StoredEpisode, _W, _WS = _ea.StoredEpisode, _ea._W, _ea._WS
_REF_JOIN = (
    "FROM follower_episode_refs r LEFT JOIN follower_episode_aliases a ON a.alias_ref=r.public_ref"
)
_EP_COLS = (
    "public_ref account_id environment symbol position_side opened_at closed_at revision payload"
)
_EP_UPD = "opened_at closed_at revision payload"
_UPSERT_EPISODE = _sh.upsert_sql("follower_episodes", _EP_COLS, "public_ref", _EP_UPD)


def _encode_decimal(value: object) -> str:
    if isinstance(value, Decimal):
        return format(value, "f")
    raise TypeError("unsupported episode value")


class EpisodeRepository(_ea._EpisodeAllocationsMixin):
    async def reserve_ref(self, scope: HistoryScope, symbol: str, leg: PosSide, anchor: str) -> str:
        _sh.ensure(symbol and anchor, "episode anchor required")
        key = (*scope.key, symbol, leg.value, anchor)
        ins = (
            "INSERT INTO follower_episode_refs VALUES (?,?,?,?,?,?)"
            " ON CONFLICT(account_id,environment,symbol,position_side,anchor) DO NOTHING"
        )
        sel = (
            f"SELECT COALESCE(a.target_ref,r.public_ref) public_ref {_REF_JOIN}"
            " WHERE r.account_id=? AND r.environment=? AND r.symbol=?"
            " AND r.position_side=? AND r.anchor=?"
        )
        async with self._db.transaction() as conn:
            await _sh.conn_run(conn, ins, (uuid.uuid4().hex, *key))
            row = await _sh.conn_one(conn, sel, key)
            return str(row["public_ref"])

    async def resolve_ref(
        self, scope: HistoryScope, symbol: str, leg: PosSide, public_ref: str
    ) -> str:
        _sh.ensure(symbol and public_ref, "episode reference required")
        sql = (
            f"SELECT COALESCE(a.target_ref,r.public_ref) public_ref {_REF_JOIN}"
            " WHERE r.public_ref=? AND r.account_id=? AND r.environment=?"
            " AND r.symbol=? AND r.position_side=?"
        )
        row = await self._one(sql, (public_ref, *scope.key, symbol, leg.value))
        _sh.ensure(row is not None, "episode reference outside scope")
        return str(row["public_ref"])

    async def save(
        self, scope: HistoryScope, episode: Episode, *, expected_revision: int
    ) -> StoredEpisode:
        async with self._db.transaction() as conn:
            return await self._save(conn, scope, episode, expected_revision)

    async def publish(
        self,
        scope: HistoryScope,
        symbol: str,
        episodes: Sequence[Episode],
        expected_revisions: Mapping[str, int],
        *,
        events: Sequence[EventDraft] = (),
        resolutions: Sequence[TradeResolutionDTO] = (),
        boundary: ProjectionBoundary | None = None,
        origin_seeds: tuple | None = None,
        origin_start_ms: int | None = None,
        now_ms: int | None = None,
        expected_facts_revision: int | None = None,
        consume_dirty_through_ms: int | None = None,
    ) -> tuple[StoredEpisode, ...]:
        refs = [ep.public_ref for ep in episodes]
        ok_refs = len(set(refs)) == len(refs) and set(refs) == set(expected_revisions)
        _sh.ensure(ok_refs, "publication requires exact unique revision set")
        _sh.ensure(all(ep.symbol == symbol for ep in episodes), "publication symbol mismatch")
        scope_sym = (*scope.key, symbol)
        if boundary is not None:
            b_sym = (boundary.account_id, boundary.environment, boundary.symbol)
            _sh.ensure(b_sym == scope_sym, "publication boundary outside scope")
        ok_now = not (resolutions or boundary is not None) or now_ms is not None
        _sh.ensure(ok_now, "lineage publication requires now_ms")
        async with self._db.transaction() as conn:
            await self._check_publish_guards(conn, scope_sym, expected_facts_revision, boundary)
            saved = []
            for ep in episodes:
                stored = await self._save(conn, scope, ep, expected_revisions[ep.public_ref])
                await self.replace_allocations(conn, scope, stored)
                saved.append(stored)
            if events:
                await EventRepository(self._db).insert_many(conn, scope, events)
            if resolutions:
                await self._record_resolutions(conn, scope, symbol, resolutions, now_ms)
            if boundary is not None:
                kw = {"origin_seeds": origin_seeds, "origin_start_ms": origin_start_ms}
                await self._store_boundary(conn, boundary, now_ms, **kw)
            if expected_facts_revision is not None and consume_dirty_through_ms is not None:
                await self._consume_dirty_frontier(
                    conn, scope_sym, expected_facts_revision, consume_dirty_through_ms, now_ms
                )
            return tuple(saved)

    async def _save(
        self, conn: aiosqlite.Connection, scope: HistoryScope, ep: Episode, expected_revision: int
    ) -> StoredEpisode:
        payload = json.dumps(
            asdict(ep), default=_encode_decimal, sort_keys=True, separators=(",", ":")
        )
        ref_sql = (
            f"SELECT 1 FROM follower_episode_refs WHERE public_ref=? AND {_WS} AND position_side=?"
        )
        ref_p = (ep.public_ref, *scope.key, ep.symbol, ep.position_side.value)
        _sh.ensure(await _sh.conn_one(conn, ref_sql, ref_p), "episode reference outside scope")
        al_sql = "SELECT 1 FROM follower_episode_aliases WHERE alias_ref=?"
        is_alias = await _sh.conn_one(conn, al_sql, (ep.public_ref,))
        _sh.ensure(not is_alias, "cannot update superseded episode")
        old_sql = "SELECT revision,payload FROM follower_episodes WHERE public_ref=?"
        old = await _sh.conn_one(conn, old_sql, (ep.public_ref,))
        rev = int(old["revision"]) if old else 0
        if rev != expected_revision:
            raise EpisodeRevisionConflict("episode revision changed")
        if old and old["payload"] == payload:
            return StoredEpisode(ep, rev)
        rev += 1
        head = (ep.public_ref, *scope.key, ep.symbol, ep.position_side.value)
        vals = (*head, ep.opened_at, ep.closed_at, rev, payload)
        await _sh.conn_run(conn, _UPSERT_EPISODE, vals)
        return StoredEpisode(ep, rev)

    async def get(self, scope: HistoryScope, ref: str) -> StoredEpisode | None:
        sql = (
            f"SELECT e.payload,e.revision {_REF_JOIN}"
            " JOIN follower_episodes e ON e.public_ref=COALESCE(a.target_ref,r.public_ref)"
            " WHERE r.public_ref=? AND r.account_id=? AND r.environment=?"
            " AND e.account_id=r.account_id AND e.environment=r.environment"
        )
        row = await self._one(sql, (ref, *scope.key))
        if row is None:
            return None
        return StoredEpisode(_ea._decode_episode(row["payload"]), int(row["revision"]))

    async def _fetch_episodes(self, where: str, params: tuple, order: str) -> list[StoredEpisode]:
        sql = f"SELECT payload,revision FROM follower_episodes WHERE {where} ORDER BY {order}"
        return _ea._decode_episodes(await self._all(sql, params))

    async def list_closed(
        self,
        scope: HistoryScope,
        *,
        symbol: str | None = None,
        since_ms: int | None = None,
        cursor: str | None = None,
        limit: int = 20,
    ) -> tuple[list[StoredEpisode], str | None]:
        _sh.check_int(limit, "episode page must be bounded", 1, 50)
        _sh.ensure(symbol is None or symbol, "episode symbol filter must be nonempty")
        if since_ms is not None:
            _sh.check_int(since_ms, "episode period must be a nonnegative time")
        params: list[object] = [*scope.key]
        where = f"{_W} AND closed_at IS NOT NULL"
        for clause, val in ((" AND symbol=?", symbol), (" AND closed_at>=?", since_ms)):
            if val is not None:
                where += clause
                params.append(val)
        if cursor is not None:
            closed, _, ref = cursor.partition(":")
            _sh.ensure(closed.isdigit() and ref, "episode cursor is invalid")
            closed_at = int(closed)
            where += " AND (closed_at<? OR (closed_at=? AND public_ref<?))"
            params.extend((closed_at, closed_at, ref))
        sql = (
            "SELECT payload,revision,closed_at,public_ref FROM follower_episodes"
            f" WHERE {where} ORDER BY closed_at DESC, public_ref DESC LIMIT ?"
        )
        rows = await self._all(sql, (*params, limit + 1))
        last = rows[limit - 1] if len(rows) > limit else None
        next_cur = f"{last['closed_at']}:{last['public_ref']}" if last is not None else None
        return _ea._decode_episodes(rows[:limit]), next_cur

    async def list_open(
        self, scope: HistoryScope, *, symbol: str | None = None
    ) -> list[StoredEpisode]:
        _sh.ensure(symbol is None or symbol, "episode symbol filter must be nonempty")
        extra, p = (
            (" AND symbol=?", (*scope.key, symbol)) if symbol is not None else ("", scope.key)
        )
        order = "opened_at DESC NULLS LAST, public_ref"
        return await self._fetch_episodes(f"{_W} AND closed_at IS NULL{extra}", p, order)

    async def list_range(
        self, scope: HistoryScope, symbol: str, start_ms: int, end_ms: int
    ) -> list[StoredEpisode]:
        _sh.ensure(symbol, "episode symbol required")
        _sh.check_range(start_ms, end_ms, "episode range must be ordered")
        where = (
            f"{_WS} AND (closed_at IS NULL OR closed_at>=?) AND (opened_at IS NULL OR opened_at<=?)"
        )
        params = (*scope.key, symbol, start_ms, end_ms)
        return await self._fetch_episodes(where, params, "COALESCE(opened_at, 0), public_ref")

    async def merge_ref(self, scope: HistoryScope, alias: str, target: str) -> None:
        _sh.ensure(alias != target, "self alias")
        sel = (
            "SELECT public_ref,symbol,position_side FROM follower_episode_refs"
            f" WHERE {_W} AND public_ref IN (?,?)"
        )
        chk = "SELECT 1 FROM follower_episode_aliases WHERE alias_ref IN (?,?)"
        pub = "SELECT 1 FROM follower_episodes WHERE public_ref=?"
        async with self._db.transaction() as conn:
            rows = await _sh.conn_all(conn, sel, (*scope.key, alias, target))
            same = len(rows) == 2 and len({(r["symbol"], r["position_side"]) for r in rows}) == 1
            _sh.ensure(same, "alias outside episode scope")
            has_alias = await _sh.conn_one(conn, chk, (alias, target))
            _sh.ensure(not has_alias, "merge requires canonical references")
            _sh.ensure(await _sh.conn_one(conn, pub, (target,)), "merge target is not published")
            await self._supersede_alias(conn, scope, alias, target)

    async def load_boundary(
        self, scope: HistoryScope, symbol: str, *, kind: str = "latest"
    ) -> ProjectionBoundary | None:
        _sh.ensure(kind in ("origin", "latest"), "boundary kind must be origin or latest")
        sql = (
            "SELECT cutoff_ms,mode,seeds_json,coverage_revision,version"
            f" FROM history_projection_boundaries WHERE {_WS} AND kind=?"
        )
        row = await self._one(sql, (*scope.key, symbol, kind))
        if row is None:
            return None
        seeds = []
        for it in json.loads(row["seeds_json"]):
            q = None if it["quantity"] is None else Decimal(it["quantity"])
            seeds.append((PosSide(it["leg"]), PositionSeed(q, it["public_ref"])))
        meta = (int(row["cutoff_ms"]), row["mode"], tuple(seeds))
        ver = (int(row["coverage_revision"]), int(row["version"]))
        return ProjectionBoundary(*scope.key, symbol, *meta, *ver)

    async def get_resolution(self, scope: HistoryScope, ref: str) -> TradeResolutionDTO | None:
        sql = (
            "SELECT kind,targets_json,reason,revision"
            f" FROM follower_episode_resolutions WHERE {_W} AND ref=?"
        )
        row = await self._one(sql, (*scope.key, ref))
        if row is None:
            return None
        targets = tuple(json.loads(row["targets_json"]))
        return TradeResolutionDTO(ref, row["kind"], targets, row["reason"], int(row["revision"]))

    async def clear_boundaries(self, scope: HistoryScope, symbol: str) -> int:
        _sh.ensure(symbol, "boundary symbol required")
        sql = f"DELETE FROM history_projection_boundaries WHERE {_WS}"
        rc, _ = await self._exec(sql, (*scope.key, symbol))
        return rc

    async def list_symbol(self, scope: HistoryScope, symbol: str) -> list[StoredEpisode]:
        _sh.ensure(symbol, "episode symbol required")
        order = "COALESCE(opened_at, 0), public_ref"
        return await self._fetch_episodes(_WS, (*scope.key, symbol), order)

    async def rebuild_allocations(self, scope: HistoryScope, symbol: str) -> int:
        _sh.ensure(symbol, "episode symbol required")
        stored = await self.list_symbol(scope, symbol)
        async with self._db.transaction() as conn:
            return sum([await self.replace_allocations(conn, scope, item) for item in stored])
