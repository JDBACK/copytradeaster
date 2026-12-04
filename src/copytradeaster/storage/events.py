"""Immutable account-owned user events for the activity feed."""

from __future__ import annotations

import json
import uuid
from collections.abc import Mapping, Sequence
from dataclasses import dataclass

import aiosqlite

from copytradeaster.storage import sql_helpers as _sh
from copytradeaster.storage.history import HistoryScope

EventKind = str
_EVENT_KINDS_RAW = (
    "POSITION_OPENED POSITION_INCREASED POSITION_REDUCED POSITION_CLOSED HISTORY_CORRECTED"
    " PROTECTION_SET PROTECTION_CHANGED PROTECTION_UNCONFIRMED RISK_CHANGED COPY_PAUSED"
    " COPY_RESUMED CONNECTIVITY_LOST CONNECTIVITY_RESTORED ENTRY_SKIPPED"
)
EVENT_KINDS: frozenset[str] = frozenset(_EVENT_KINDS_RAW.split())
FactValue = str | int | bool | None
MAX_PAGE = 200
_W = "account_id=? AND environment=?"
_SELECT = (
    "SELECT seq,event_ref,trade_ref,kind,occurred_at,recorded_at,"
    "facts,dedup_key,notify_eligible FROM user_activity_events"
)
_INSERT_EVENT = (
    "INSERT INTO user_activity_events(event_ref,account_id,environment,trade_ref,kind,"
    "occurred_at,recorded_at,facts,dedup_key,notify_eligible)"
    f" VALUES ({_sh.marks(10)}) ON CONFLICT(account_id,environment,dedup_key) DO NOTHING"
)


@dataclass(frozen=True, slots=True)
class UserEvent:
    event_ref: str
    kind: EventKind
    trade_ref: str | None
    occurred_at: int
    recorded_at: int
    facts: Mapping[str, FactValue]
    dedup_key: str
    notify_eligible: bool


@dataclass(frozen=True, slots=True)
class StoredEvent:
    scope: HistoryScope
    event: UserEvent
    seq: int


@dataclass(frozen=True, slots=True)
class EventDraft:
    kind: EventKind
    trade_ref: str | None
    occurred_at: int
    recorded_at: int
    facts: dict[str, FactValue]
    dedup_key: str
    notify_eligible: bool


class EventRepository(_sh.HistoryRepo):
    async def record(
        self,
        scope: HistoryScope,
        *,
        kind: str,
        occurred_at: int,
        recorded_at: int,
        facts: Mapping[str, FactValue],
        dedup_key: str,
        trade_ref: str | None = None,
        notify_eligible: bool = False,
    ) -> StoredEvent:
        d = EventDraft(
            kind, trade_ref, occurred_at, recorded_at, dict(facts), dedup_key, notify_eligible
        )
        sel = f"{_SELECT} WHERE {_W} AND dedup_key=?"
        async with self._db.transaction() as conn:
            await self.insert_many(conn, scope, [d], event_refs=[uuid.uuid4().hex])
            row = await _sh.conn_one(conn, sel, (*scope.key, dedup_key))
        if row is None:
            raise RuntimeError("event write lost its own row")
        return _decode(scope, row)

    async def insert_many(
        self,
        conn: aiosqlite.Connection,
        scope: HistoryScope,
        drafts: Sequence[EventDraft],
        *,
        event_refs: Sequence[str] | None = None,
    ) -> None:
        refs = list(event_refs) if event_refs is not None else [uuid.uuid4().hex for _ in drafts]
        ok = len(refs) == len(drafts) and len({d.dedup_key for d in drafts}) == len(drafts)
        _sh.ensure(ok, "event batch requires unique refs and dedup keys")
        for ref, params in zip(refs, [_validated_draft(d) for d in drafts], strict=True):
            await _sh.conn_run(conn, _INSERT_EVENT, (ref, *scope.key, *params))

    async def get(self, scope: HistoryScope, event_ref: str) -> StoredEvent | None:
        row = await self._one(f"{_SELECT} WHERE {_W} AND event_ref=?", (*scope.key, event_ref))
        return _decode(scope, row) if row is not None else None

    async def _list_after_seq(
        self,
        scope: HistoryScope,
        after_seq: int,
        limit: int,
        extra: str = "",
        extra_p: Sequence = (),
    ) -> list[StoredEvent]:
        _sh.check_int(after_seq, "feed cursor must be a nonnegative integer")
        _sh.check_int(limit, "feed page must be bounded", 1, MAX_PAGE)
        sql = f"{_SELECT} WHERE {_W} AND seq>?{extra} ORDER BY seq ASC LIMIT ?"
        rows = await self._all(sql, (*scope.key, after_seq, *extra_p, limit))
        return [_decode(scope, row) for row in rows]

    async def list_owned(
        self,
        scope: HistoryScope,
        *,
        kinds: Sequence[str] | None = None,
        after_seq: int = 0,
        limit: int = 50,
    ) -> list[StoredEvent]:
        clean = _validate_kinds(kinds)
        extra = f" AND kind IN ({_sh.marks(len(clean))})" if clean else ""
        return await self._list_after_seq(scope, after_seq, limit, extra, clean)

    async def list_by_trade(
        self, scope: HistoryScope, trade_ref: str, *, after_seq: int = 0, limit: int = 50
    ) -> list[StoredEvent]:
        _sh.ensure(trade_ref, "trade ref required")
        return await self._list_after_seq(scope, after_seq, limit, " AND trade_ref=?", (trade_ref,))

    async def list_by_family(
        self, scope: HistoryScope, refs: tuple[str, ...], *, after_seq: int, limit: int
    ) -> list[StoredEvent]:
        _sh.ensure(refs and all(isinstance(r, str) and r for r in refs), "trade refs required")
        extra = f" AND trade_ref IN ({_sh.marks(len(refs))})"
        return await self._list_after_seq(scope, after_seq, limit, extra, refs)

    async def list_feed_page(
        self,
        scope: HistoryScope,
        *,
        kinds: Sequence[str] | None = None,
        high_water: int | None = None,
        last_occurred_at: int | None = None,
        last_seq: int | None = None,
        limit: int = 50,
    ) -> tuple[list[StoredEvent], int]:
        clean = _validate_kinds(kinds)
        if high_water is not None:
            _sh.check_int(high_water, "feed high-water must be a nonnegative integer")
        _sh.ensure(
            (last_occurred_at is None) == (last_seq is None), "feed page position is invalid"
        )
        if last_occurred_at is not None and last_seq is not None:
            _sh.check_int(last_occurred_at, "feed page position is invalid")
            _sh.check_int(last_seq, "feed page position is invalid", 1)
        _sh.check_int(limit, "feed page must be bounded", 1, MAX_PAGE)
        if high_water is None:
            _sh.ensure(last_occurred_at is None, "feed page position requires a pinned high-water")
            pinned = await self.max_seq(scope)
        else:
            pinned = high_water
            ok_seq = last_seq is None or last_seq <= pinned
            _sh.ensure(ok_seq, "feed page position is beyond the pinned snapshot")
        params: list[object] = [*scope.key, pinned]
        where = f"{_W} AND seq<=?"
        if clean:
            where += f" AND kind IN ({_sh.marks(len(clean))})"
            params.extend(clean)
        if last_occurred_at is not None and last_seq is not None:
            where += " AND (occurred_at < ? OR (occurred_at = ? AND seq < ?))"
            params.extend((last_occurred_at, last_occurred_at, last_seq))
        sql = f"{_SELECT} WHERE {where} ORDER BY occurred_at DESC, seq DESC LIMIT ?"
        return [_decode(scope, row) for row in await self._all(sql, (*params, limit))], pinned

    async def max_seq(self, scope: HistoryScope) -> int:
        sql = f"SELECT MAX(seq) AS max_seq FROM user_activity_events WHERE {_W}"
        row = await self._one(sql, scope.key)
        return 0 if row is None or row["max_seq"] is None else int(row["max_seq"])


def _validate_kinds(kinds: Sequence[str] | None) -> tuple[str, ...]:
    if kinds is None:
        return ()
    out = tuple(kinds)
    _sh.ensure(out and all(k in EVENT_KINDS for k in out), "unknown event kind filter")
    return out


def _validated_draft(d: EventDraft) -> tuple:
    _sh.ensure(d.kind in EVENT_KINDS, "unknown event kind")
    for ts in (d.occurred_at, d.recorded_at):
        _sh.check_int(ts, "event timestamps must be nonnegative integers")
    _sh.ensure(d.dedup_key, "event dedup key required")
    _sh.ensure(d.trade_ref is None or d.trade_ref, "trade ref must be opaque or absent")
    _sh.ensure(isinstance(d.facts, Mapping) and d.facts, "event facts must be a nonempty object")
    for k, v in d.facts.items():
        _sh.ensure(isinstance(k, str) and k, "event fact keys must be nonempty strings")
        ok = not isinstance(v, float) and isinstance(v, (str, int, bool, type(None)))
        _sh.ensure(ok, "event fact values must be strings, integers, booleans or null")
    facts_json = json.dumps(dict(d.facts), sort_keys=True, separators=(",", ":"))
    head = (d.trade_ref, d.kind, d.occurred_at, d.recorded_at)
    return (*head, facts_json, d.dedup_key, int(bool(d.notify_eligible)))


def _decode(scope: HistoryScope, r: object) -> StoredEvent:
    data = json.loads(r["facts"])
    _sh.ensure(isinstance(data, dict), "stored event facts are not an object")
    tref = r["trade_ref"]
    head = (str(r["event_ref"]), str(r["kind"]), None if tref is None else str(tref))
    times = (int(r["occurred_at"]), int(r["recorded_at"]))
    ev = UserEvent(*head, *times, data, str(r["dedup_key"]), bool(r["notify_eligible"]))
    return StoredEvent(scope, ev, int(r["seq"]))
