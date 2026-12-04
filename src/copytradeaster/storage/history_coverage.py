"""History scope, fact batch insertion, coverage interval math, and coverage mixin."""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass
from typing import Any

import aiosqlite

from copytradeaster.aster.models import IncomeDTO, UserTradeDTO
from copytradeaster.domain.models import format_money as _decimal_text
from copytradeaster.history.models import ImportDelta
from copytradeaster.history.reader import Span, Window, WindowRead
from copytradeaster.storage import sql_helpers as _sh

_W = "account_id=? AND environment=?"
_WS = f"{_W} AND symbol=?"
_W_STREAM = f"{_W} AND stream=? AND symbol=?"
_ALLOWED_SPAN_COLUMNS: frozenset[str] = frozenset({"occurred_at"})
_FACT_KEYS: dict[str, tuple[str, ...]] = {
    "follower_fills": ("account_id", "environment", "symbol", "exchange_trade_id"),
    "follower_cash_flows": ("account_id", "environment", "income_type", "tran_id"),
}
_SCOPE_COLS = "account_id environment symbol facts_revision updated_at dirty_from_ms"
_UPSERT_SCOPE = _sh.upsert_sql("history_scope_state", _SCOPE_COLS, "account_id,environment,symbol")
_SYNC_COLS = "account_id environment stream symbol start_ms end_ms state checked_at"
_SYNC_KEY = "account_id,environment,stream,symbol,start_ms,end_ms"
_UPSERT_SYNC = _sh.upsert_sql(
    "history_sync_state", _SYNC_COLS, _SYNC_KEY, update="state checked_at"
)
_SCOPE_ST_SQL = f"SELECT facts_revision,dirty_from_ms FROM history_scope_state WHERE {_WS}"
_COMPLETE_IV_SQL = (
    f"SELECT start_ms,end_ms FROM history_sync_state WHERE {_W_STREAM}"
    " AND state='complete' ORDER BY start_ms"
)


def _col_map(spec: str) -> tuple[tuple[str, str], ...]:
    return tuple((p[0], p[-1]) for item in spec.split() for p in (item.split(":"),))


_FILL_MAP = _col_map(
    "symbol side positionSide:position_side qty price quoteQty:quote_qty"
    " realizedPnl:realized_pnl commission commissionAsset:commission_asset time:executed_at"
)
_INCOME_MAP = _col_map(
    "symbol incomeType:income_type income:amount asset time:occurred_at"
    " tranId:tran_id tradeId:exchange_trade_id"
)


class HistoryConflictError(ValueError):
    """The same exchange identity arrived with different canonical facts."""


@dataclass(frozen=True, slots=True)
class HistoryScope:
    account_id: str
    environment: str

    def __post_init__(self) -> None:
        ok = bool(self.account_id) and self.environment in {"testnet", "mainnet", "shadow"}
        _sh.ensure(ok, "invalid history scope")

    @property
    def key(self) -> tuple[str, str]:
        return (self.account_id, self.environment)


def _bound_span(
    clauses: list[str], params: list[object], column: str, start_ms: int | None, end_ms: int | None
) -> None:
    _sh.ensure(column in _ALLOWED_SPAN_COLUMNS, f"unsupported span column: {column!r}")
    for op, val in ((">=", start_ms), ("<=", end_ms)):
        if val is not None:
            clauses.append(f"{column}{op}?")
            params.append(int(val))


def _decode_fill(row: Any) -> UserTradeDTO:
    kw = {dst: row[src] for dst, src in _FILL_MAP}
    return UserTradeDTO(id=int(row["exchange_trade_id"]), orderId=int(row["order_id"]), **kw)


def _decode_income(row: Any) -> IncomeDTO:
    return IncomeDTO(**{dst: row[src] for dst, src in _INCOME_MAP})


def _validate_window_result(window: Window, result: WindowRead) -> None:
    parts = sorted(result.complete + result.pending + result.saturated, key=lambda w: w.start)
    cur = window.start
    for part in parts:
        ok = part.start == cur and part.end <= window.end
        _sh.ensure(ok, "coverage must partition requested window")
        cur = part.end + 1
    _sh.ensure(cur == window.end + 1, "coverage must partition requested window")
    known = result.complete + result.saturated
    _sh.ensure(
        all(any(w.start <= r.time <= w.end for w in known) for r in result.rows),
        "facts outside verified windows",
    )


def _new_coverage_start(
    before: tuple[tuple[int, int], ...], after: tuple[tuple[int, int], ...]
) -> int | None:
    earliest: int | None = None
    for start, end in after:
        cursor = start
        for prev_start, prev_end in before:
            if prev_end < cursor:
                continue
            if prev_start > cursor:
                break
            cursor = max(cursor, prev_end + 1)
            if cursor > end:
                break
        if cursor <= end:
            earliest = cursor if earliest is None else min(earliest, cursor)
    return earliest


async def _insert_facts(
    conn: aiosqlite.Connection, table: str, key_columns: tuple[str, ...], rows: list[tuple]
) -> int:
    _sh.ensure(table in _FACT_KEYS, f"unsupported fact table: {table!r}")
    _sh.ensure(key_columns == _FACT_KEYS[table], f"unsupported fact key columns: {key_columns!r}")
    inserted = 0
    for offset in range(0, len(rows), 200):
        chunk = rows[offset : offset + 200]
        keyed: dict[tuple, tuple] = {}
        for row in chunk:
            key = row[:4]
            if key in keyed and keyed[key] != row:
                raise HistoryConflictError("conflicting history identity")
            keyed[key] = row
        marks = ",".join("(?,?,?,?)" for _ in keyed)
        sql = f"SELECT * FROM {table} WHERE ({','.join(key_columns)}) IN ({marks})"
        for old in await _sh.conn_all(conn, sql, tuple(v for k in keyed for v in k)):
            key = tuple(old)[:4]
            if tuple(old) != keyed[key]:
                raise HistoryConflictError("conflicting history identity")
            del keyed[key]
        if keyed:
            ins = f"INSERT INTO {table} VALUES ({_sh.marks(len(chunk[0]))})"
            await _sh.conn_many(conn, ins, list(keyed.values()))
            inserted += len(keyed)
    return inserted


async def _commit_windows(
    conn: aiosqlite.Connection,
    scope: HistoryScope,
    stream: str,
    symbol: str,
    window: Window,
    result: WindowRead,
    checked_at: int,
) -> None:
    params = (*scope.key, stream, symbol)
    del_sql = f"DELETE FROM history_sync_state WHERE {_W_STREAM} AND start_ms=? AND end_ms=?"
    await _sh.conn_run(conn, del_sql, (*params, window.start, window.end))
    for state in ("complete", "pending", "saturated"):
        ts = checked_at if state != "pending" else None
        for part in getattr(result, state):
            await _sh.conn_run(conn, _UPSERT_SYNC, (*params, part.start, part.end, state, ts))
    sel = (
        f"SELECT start_ms,end_ms,checked_at FROM history_sync_state WHERE {_W_STREAM}"
        " AND state='complete' ORDER BY start_ms"
    )
    rows = await _sh.conn_all(conn, sel, params)
    merged: list[list[int]] = []
    for start, end, checked in (tuple(r) for r in rows):
        if merged and start <= merged[-1][1] + 1:
            merged[-1][1], merged[-1][2] = max(merged[-1][1], end), min(merged[-1][2], checked)
        else:
            merged.append([start, end, checked])
    if len(merged) != len(rows):
        del_c = f"DELETE FROM history_sync_state WHERE {_W_STREAM} AND state='complete'"
        await _sh.conn_run(conn, del_c, params)
        ins = "INSERT INTO history_sync_state VALUES (?,?,?,?,?,?,'complete',?)"
        await _sh.conn_many(conn, ins, [(*params, s, e, c) for s, e, c in merged])


class _HistoryCoverageMixin(_sh.HistoryRepo):
    async def commit_fills(
        self,
        scope: HistoryScope,
        symbol: str,
        window: Window,
        result: WindowRead[UserTradeDTO],
        *,
        checked_at: int,
    ) -> ImportDelta:
        _sh.ensure(symbol and all(r.symbol == symbol for r in result.rows), "fill symbol mismatch")
        _validate_window_result(window, result)
        ss, fills_p = (*scope.key, symbol), (*scope.key, "fills", symbol)
        batch = []
        for r in result.rows:
            h = (*ss, str(r.trade_id), str(r.order_id), r.side.value, r.position_side.value)
            nums = [_decimal_text(v) for v in (r.qty, r.price, r.quote_qty, r.realized_pnl)]
            batch.append((*h, *nums, _decimal_text(r.commission), r.commission_asset, r.time))
        fr_sql = (
            f"SELECT MAX(end_ms) FROM history_sync_state WHERE {_WS}"
            " AND stream='fills' AND state='complete'"
        )
        async with self._db.transaction() as conn:

            async def _iv() -> tuple[tuple[int, int], ...]:
                rows = await _sh.conn_all(conn, _COMPLETE_IV_SQL, fills_p)
                return tuple((int(r[0]), int(r[1])) for r in rows)

            before = await _iv()
            inserted = await _insert_facts(
                conn, "follower_fills", _FACT_KEYS["follower_fills"], batch
            )
            await _commit_windows(conn, scope, "fills", symbol, window, result, checked_at)
            after = await _iv()
            changed = min((r.time for r in result.rows), default=None) if inserted else None
            cov_parts = (_new_coverage_start(before, after), _new_coverage_start(after, before))
            cov_from = min((v for v in cov_parts if v is not None), default=None)
            dirty = min((v for v in (changed, cov_from) if v is not None), default=None)
            st = await _sh.conn_one(conn, _SCOPE_ST_SQL, ss)
            rev = int(st[0]) if st is not None else 0
            pending = None if st is None or st[1] is None else int(st[1])
            if dirty is not None:
                rev += 1
                pending = dirty if pending is None else min(pending, dirty)
                await _sh.conn_run(conn, _UPSERT_SCOPE, (*ss, rev, checked_at, pending))
            fr = await _sh.conn_one(conn, fr_sql, ss)
            frontier = fr[0] if fr and fr[0] is not None else None
            head = (inserted, changed, before != after, cov_from)
            return ImportDelta(*head, frontier, rev, pending, result.requests)

    async def commit_income(
        self, scope: HistoryScope, window: Window, result: WindowRead[IncomeDTO], *, checked_at: int
    ) -> None:
        _validate_window_result(window, result)
        rows = []
        for r in result.rows:
            h = (*scope.key, r.income_type, r.tran_id, r.symbol, r.asset)
            rows.append((*h, _decimal_text(r.income), r.time, r.trade_id))
        async with self._db.transaction() as conn:
            await _insert_facts(
                conn, "follower_cash_flows", _FACT_KEYS["follower_cash_flows"], rows
            )
            await _commit_windows(conn, scope, "income", "", window, result, checked_at)

    async def facts_revision(self, scope: HistoryScope, symbol: str) -> int:
        return (await self.projection_state(scope, symbol))[0]

    async def projection_state(self, scope: HistoryScope, symbol: str) -> tuple[int, int | None]:
        row = await self._one(_SCOPE_ST_SQL, (*scope.key, symbol))
        if row is None:
            return 0, None
        dirty = row["dirty_from_ms"]
        return int(row["facts_revision"]), None if dirty is None else int(dirty)

    async def complete_frontier_span(self, scope: HistoryScope, symbol: str) -> Span | None:
        sql = (
            f"SELECT start_ms,end_ms FROM history_sync_state WHERE {_WS}"
            " AND stream='fills' AND state='complete' ORDER BY end_ms DESC,start_ms DESC LIMIT 1"
        )
        row = await self._one(sql, (*scope.key, symbol))
        return None if row is None else Span(int(row["start_ms"]), int(row["end_ms"]))

    async def windows(
        self,
        scope: HistoryScope,
        stream: str,
        symbol: str,
        *,
        start_ms: int | None = None,
        end_ms: int | None = None,
    ) -> list:
        clauses = ["account_id=?", "environment=?", "stream=?", "symbol=?"]
        params: list[object] = [*scope.key, stream, symbol]
        for clause, val in (("end_ms>=?", start_ms), ("start_ms<=?", end_ms)):
            if val is not None:
                clauses.append(clause)
                params.append(int(val))
        sql = (
            "SELECT start_ms,end_ms,state,checked_at FROM history_sync_state"
            f" WHERE {' AND '.join(clauses)} ORDER BY start_ms"
        )
        return await self._all(sql, tuple(params))

    async def coverage_from(self, scope: HistoryScope) -> int | None:
        sql = (
            f"SELECT MIN(start_ms) AS start_ms FROM history_sync_state WHERE {_W}"
            " AND stream='fills' AND state='complete'"
        )
        row = await self._one(sql, scope.key)
        return None if row is None or row["start_ms"] is None else int(row["start_ms"])

    async def coverage_complete(
        self,
        scope: HistoryScope,
        *,
        symbol: str | None = None,
        required_symbols: Sequence[str] = (),
    ) -> bool:
        extra, params = (
            (" AND symbol=?", (*scope.key, symbol)) if symbol is not None else ("", scope.key)
        )
        sql = (
            "SELECT symbol, start_ms, end_ms, state FROM history_sync_state"
            f" WHERE {_W} AND stream='fills'{extra} ORDER BY symbol, start_ms, end_ms"
        )
        by_sym: dict[str, list[tuple[int, int]]] = {}
        for row in await self._all(sql, params):
            s, e = int(row["start_ms"]), int(row["end_ms"])
            if str(row["state"]) != "complete" or e < s:
                return False
            by_sym.setdefault(str(row["symbol"]), []).append((s, e))
        if not by_sym or any(req not in by_sym for req in required_symbols):
            return False
        for ivs in by_sym.values():
            ivs.sort()
            cur_end = ivs[0][1]
            for s, e in ivs[1:]:
                if s > cur_end + 1:
                    return False
                cur_end = max(cur_end, e)
        return True
