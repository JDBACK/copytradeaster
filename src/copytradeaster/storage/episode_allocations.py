"""Episode fill-allocation index, lineage/boundary codecs, alias families, and cursors."""

from __future__ import annotations

import base64
import binascii
import json
from collections.abc import Sequence
from dataclasses import dataclass
from decimal import Decimal
from typing import Any

import aiosqlite

from copytradeaster.domain.models import PosSide
from copytradeaster.history.models import (
    Episode,
    FillAllocation,
    ProjectionBoundary,
    TradeResolutionDTO,
)
from copytradeaster.storage import sql_helpers as _sh
from copytradeaster.storage.history import HistoryScope

_W, _WS = "account_id=? AND environment=?", "account_id=? AND environment=? AND symbol=?"
_ALLOC_CURSOR_VERSION = 1
_ALLOC_ROLES = ("entry", "exit", "unknown")
_EP_DEC_RAW = "remaining_qty entry_qty entry_quote exit_qty exit_quote realized_pnl_gross"
_EPISODE_DECIMALS = tuple(_EP_DEC_RAW.split())
_UPSERT_ALIAS = _sh.upsert_sql("follower_episode_aliases", "alias_ref target_ref", "alias_ref")
_RES_COLS = "account_id environment symbol ref kind targets_json reason revision updated_at"
_RES_UPD = "kind targets_json reason revision updated_at"
_UPSERT_RES = _sh.upsert_sql(
    "follower_episode_resolutions", _RES_COLS, "account_id,environment,ref", _RES_UPD
)
_BND_COLS = (
    "account_id environment symbol kind cutoff_ms mode seeds_json"
    " coverage_revision version updated_at"
)
_BND_UPD = "cutoff_ms mode seeds_json coverage_revision version updated_at"
_UPSERT_BOUNDARY = _sh.upsert_sql(
    "history_projection_boundaries", _BND_COLS, "account_id,environment,symbol,kind", _BND_UPD
)


class EpisodeRevisionConflict(ValueError):
    """Another projection won; caller must rebuild from current facts."""


@dataclass(frozen=True, slots=True)
class StoredEpisode:
    episode: Episode
    revision: int


@dataclass(frozen=True, slots=True)
class AllocatedFill:
    trade_ref: str
    exchange_trade_id: str
    order_id: str
    side: str
    position_side: str
    quantity: Decimal
    price: Decimal
    exchange_realized_pnl: Decimal
    occurred_at: int
    role: str
    allocated_qty: Decimal
    allocated_realized_gross: Decimal


def _decode_episode(payload: str) -> Episode:
    data = json.loads(payload)
    for k in _EPISODE_DECIMALS:
        if data[k] is not None:
            data[k] = Decimal(data[k])
    data["position_side"] = PosSide(data["position_side"])
    data["allocations"] = tuple(
        FillAllocation(**{**it, "quantity": Decimal(it["quantity"])}) for it in data["allocations"]
    )
    return Episode(**data)


def _decode_episodes(rows: Sequence) -> list[StoredEpisode]:
    return [StoredEpisode(_decode_episode(r["payload"]), int(r["revision"])) for r in rows]


def _decode_alloc_cursor(cursor: str) -> tuple[dict[str, int], tuple[int, str, str]]:
    try:
        p = json.loads(base64.urlsafe_b64decode(cursor.encode("ascii")).decode("utf-8"))
        revs = {str(r): int(v) for r, v in p["rev"].items()}
        pos = (int(p["pos"][0]), str(p["pos"][1]), str(p["pos"][2]))
        bad = p.get("v") != _ALLOC_CURSOR_VERSION or not revs or pos[2] not in _ALLOC_ROLES
        _sh.ensure(not bad and pos[0] >= 0 and pos[1], "allocated fills cursor is invalid")
    except (ValueError, KeyError, TypeError, AttributeError, IndexError, binascii.Error) as exc:
        raise ValueError("allocated fills cursor is invalid") from exc
    return revs, pos


def _decode_allocated(r: Any) -> AllocatedFill:
    head = (str(r["trade_ref"]), str(r["exchange_trade_id"]), str(r["order_id"]), str(r["side"]))
    nums = (Decimal(str(r["qty"])), Decimal(str(r["price"])), Decimal(str(r["realized_pnl"])))
    tail = (Decimal(str(r["allocated_qty"])), Decimal(str(r["allocated_realized_gross"])))
    pos_r = (str(r["position_side"]), *nums, int(r["occurred_at"]), str(r["role"]))
    return AllocatedFill(*head, *pos_r, *tail)


def _encode_seeds(seeds: tuple) -> str:
    items = []
    for leg, s in seeds:
        q = None if s.quantity is None else format(s.quantity, "f")
        items.append({"leg": leg.value, "quantity": q, "public_ref": s.public_ref})
    return json.dumps(items, sort_keys=True)


class _EpisodeAllocationsMixin(_sh.HistoryRepo):
    async def _supersede_alias(
        self, conn: aiosqlite.Connection, scope: HistoryScope, alias: str, target: str
    ) -> None:
        upd = "UPDATE follower_episode_aliases SET target_ref=? WHERE target_ref=?"
        await _sh.conn_run(conn, upd, (target, alias))
        await _sh.conn_run(conn, _UPSERT_ALIAS, (alias, target))
        await _sh.conn_run(conn, "DELETE FROM follower_episodes WHERE public_ref=?", (alias,))
        del_a = f"DELETE FROM follower_episode_allocations WHERE {_W} AND trade_ref=?"
        await _sh.conn_run(conn, del_a, (*scope.key, alias))

    async def _check_publish_guards(
        self,
        conn: aiosqlite.Connection,
        scope_sym: tuple[str, str, str],
        expected_facts_revision: int | None,
        boundary: ProjectionBoundary | None,
    ) -> None:
        if expected_facts_revision is not None:
            sql = f"SELECT facts_revision FROM history_scope_state WHERE {_WS}"
            st = await _sh.conn_one(conn, sql, scope_sym)
            if (int(st[0]) if st is not None else 0) != expected_facts_revision:
                raise EpisodeRevisionConflict("history facts revision changed")
        if boundary is not None:
            b_sql = (
                f"SELECT version FROM history_projection_boundaries WHERE {_WS} AND kind='latest'"
            )
            prior = await _sh.conn_one(conn, b_sql, scope_sym)
            v = boundary.version
            ok = prior is None if v == 1 else (prior is not None and int(prior[0]) == v - 1)
            if not ok:
                raise EpisodeRevisionConflict("projection boundary changed")

    async def _consume_dirty_frontier(
        self,
        conn: aiosqlite.Connection,
        scope_sym: tuple[str, str, str],
        expected_facts_revision: int,
        consume_dirty_through_ms: int,
        now_ms: int | None,
    ) -> None:
        fr_sql = (
            f"SELECT MAX(end_ms) FROM history_sync_state WHERE {_WS}"
            " AND stream='fills' AND state='complete'"
        )
        fr = await _sh.conn_one(conn, fr_sql, scope_sym)
        if fr is not None and fr[0] is not None and int(fr[0]) <= consume_dirty_through_ms:
            ts = consume_dirty_through_ms if now_ms is None else now_ms
            upd = (
                f"UPDATE history_scope_state SET dirty_from_ms=NULL,updated_at=? WHERE {_WS}"
                " AND facts_revision=? AND dirty_from_ms IS NOT NULL AND dirty_from_ms<=?"
            )
            params = (ts, *scope_sym, expected_facts_revision, consume_dirty_through_ms)
            await _sh.conn_run(conn, upd, params)

    async def _record_resolutions(
        self,
        conn: aiosqlite.Connection,
        scope: HistoryScope,
        symbol: str,
        resolutions: Sequence[TradeResolutionDTO],
        now_ms: int,
    ) -> None:
        for res in resolutions:
            _sh.ensure(res.ref and res.reason, "resolution requires ref and reason")
            is_single = res.kind in ("alias", "merge")
            ok_t = not is_single or len(res.targets) == 1
            _sh.ensure(ok_t, "alias/merge resolution needs exactly one target")
            head = (*scope.key, symbol, res.ref, res.kind, json.dumps(list(res.targets)))
            await _sh.conn_run(conn, _UPSERT_RES, (*head, res.reason, res.revision, now_ms))
            if is_single:
                await self._supersede_alias(conn, scope, res.ref, res.targets[0])

    async def _store_boundary(
        self,
        conn: aiosqlite.Connection,
        boundary: ProjectionBoundary,
        now_ms: int,
        *,
        origin_seeds: tuple | None = None,
        origin_start_ms: int | None = None,
    ) -> None:
        rows = [("latest", boundary.cutoff_ms, _encode_seeds(boundary.seeds))]
        if origin_start_ms is not None:
            o_seeds = boundary.seeds if origin_seeds is None else origin_seeds
            rows.append(("origin", origin_start_ms, _encode_seeds(o_seeds)))
        scope_sym = (boundary.account_id, boundary.environment, boundary.symbol)
        tail = (boundary.coverage_revision, boundary.version, now_ms)
        for kind, cutoff, seeds_json in rows:
            vals = (*scope_sym, kind, cutoff, boundary.mode, seeds_json, *tail)
            await _sh.conn_run(conn, _UPSERT_BOUNDARY, vals)

    async def replace_allocations(
        self, conn: aiosqlite.Connection, scope: HistoryScope, stored: StoredEpisode
    ) -> int:
        ep = stored.episode
        del_sql = f"DELETE FROM follower_episode_allocations WHERE {_W} AND trade_ref=?"
        await _sh.conn_run(conn, del_sql, (*scope.key, ep.public_ref))
        exits = sum(1 for a in ep.allocations if a.role == "exit")
        total, accrued, seen = ep.exit_qty, Decimal(0), 0
        head = (*scope.key, ep.symbol, ep.position_side.value, ep.public_ref)
        ins = f"INSERT INTO follower_episode_allocations VALUES ({_sh.marks(10)})"
        for alloc in ep.allocations:
            if alloc.role == "exit":
                seen += 1
                rem = ep.realized_pnl_gross - accrued
                part = ep.realized_pnl_gross * alloc.quantity / total if total else Decimal(0)
                gross = part if seen < exits else rem
                accrued += gross
            else:
                gross = Decimal(0)
            aq = "0" if alloc.quantity == 0 else format(alloc.quantity, "f")
            ag = "0" if gross == 0 else format(gross, "f")
            vals = (*head, str(alloc.trade_id), alloc.role, aq, ag, alloc.occurred_at)
            await _sh.conn_run(conn, ins, vals)
        return len(ep.allocations)

    async def alias_family(self, scope: HistoryScope, canonical_ref: str) -> tuple[str, ...]:
        _sh.ensure(canonical_ref, "episode ref required")
        targets: dict[str, str] = {}
        r_sql = (
            "SELECT ref,targets_json FROM follower_episode_resolutions"
            f" WHERE {_W} AND kind IN ('alias','merge')"
        )
        for row in await self._all(r_sql, scope.key):
            try:
                (target,) = tuple(json.loads(row["targets_json"]))
            except (ValueError, TypeError):
                continue
            targets[str(row["ref"])] = str(target)
        a_sql = (
            "SELECT a.alias_ref,a.target_ref FROM follower_episode_aliases a"
            " JOIN follower_episode_refs r ON r.public_ref=a.alias_ref"
            " WHERE r.account_id=? AND r.environment=?"
        )
        for row in await self._all(a_sql, scope.key):
            targets[str(row["alias_ref"])] = str(row["target_ref"])

        def resolves_to(ref: str) -> bool:
            seen = {ref}
            while ref in targets:
                ref = targets[ref]
                if ref == canonical_ref:
                    return True
                if ref in seen:
                    return False
                seen.add(ref)
            return False

        return (canonical_ref, *sorted(ref for ref in targets if resolves_to(ref)))

    async def _allocation_revisions(
        self, scope: HistoryScope, refs: tuple[str, ...]
    ) -> dict[str, int]:
        revs: dict[str, int] = {}
        ep_sql = f"SELECT revision FROM follower_episodes WHERE {_W} AND public_ref=?"
        rs_sql = f"SELECT revision FROM follower_episode_resolutions WHERE {_W} AND ref=?"
        for ref in refs:
            p = (*scope.key, ref)
            row = await self._one(ep_sql, p) or await self._one(rs_sql, p)
            revs[ref] = int(row["revision"]) if row is not None else 0
        return revs

    async def list_allocated_fills(
        self,
        scope: HistoryScope,
        canonical_refs: Sequence[str],
        cursor: str | None = None,
        limit: int = 20,
    ) -> tuple[list[AllocatedFill], str | None]:
        refs = tuple(canonical_refs)
        ok_refs = bool(refs) and all(refs) and len(set(refs)) == len(refs)
        _sh.ensure(ok_refs, "allocated fills require unique episode refs")
        _sh.check_int(limit, "allocated fills page must be bounded", 1, 50)
        ok_cur = cursor is None or (isinstance(cursor, str) and bool(cursor))
        _sh.ensure(ok_cur, "allocated fills cursor is invalid")
        revisions = await self._allocation_revisions(scope, refs)
        after: tuple[int, str, str] | None = None
        if cursor is not None:
            wanted, after = _decode_alloc_cursor(cursor)
            if wanted != revisions:
                raise EpisodeRevisionConflict("episode revision changed")
        sql = (
            "SELECT a.trade_ref,a.exchange_trade_id,a.position_side,a.role,"
            "a.allocated_qty,a.allocated_realized_gross,a.occurred_at,"
            "f.order_id,f.side,f.qty,f.price,f.realized_pnl,f.executed_at"
            " FROM follower_episode_allocations a"
            " JOIN follower_fills f ON f.account_id=a.account_id AND f.environment=a.environment"
            " AND f.symbol=a.symbol AND f.exchange_trade_id=a.exchange_trade_id"
            f" WHERE a.account_id=? AND a.environment=? AND a.trade_ref IN ({_sh.marks(len(refs))})"
            " ORDER BY a.occurred_at,length(a.exchange_trade_id),a.exchange_trade_id,a.role"
        )
        items = [_decode_allocated(r) for r in await self._all(sql, (*scope.key, *refs))]
        if after is not None:
            k = (after[0], len(after[1]), after[1], after[2])
            items = [
                i
                for i in items
                if (i.occurred_at, len(i.exchange_trade_id), i.exchange_trade_id, i.role) > k
            ]
        shown, next_cur = items[:limit], None
        if len(items) > limit:
            last = shown[-1]
            body = {
                "v": _ALLOC_CURSOR_VERSION,
                "rev": dict(sorted(revisions.items())),
                "pos": [last.occurred_at, last.exchange_trade_id, last.role],
            }
            raw = json.dumps(body, sort_keys=True, separators=(",", ":")).encode("utf-8")
            next_cur = base64.urlsafe_b64encode(raw).decode("ascii")
        return shown, next_cur
