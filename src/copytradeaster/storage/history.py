"""Atomic follower facts and import coverage repository, isolated by account/environment."""

from __future__ import annotations

from collections.abc import Sequence

from copytradeaster.aster.models import IncomeDTO, OrderDTO, UserTradeDTO
from copytradeaster.domain.coercion import as_utc_datetime
from copytradeaster.domain.models import format_money as _decimal_text
from copytradeaster.history.reader import Span, Window
from copytradeaster.storage import history_coverage as _hc
from copytradeaster.storage import sql_helpers as _sh

HistoryConflictError, HistoryScope = _hc.HistoryConflictError, _hc.HistoryScope
_bound_span, _insert_facts = _hc._bound_span, _hc._insert_facts
_W, _WS = _hc._W, _hc._WS
_FILL_ORDER = "ORDER BY executed_at, length(exchange_trade_id), exchange_trade_id"
_HISTORY_TABLES_RAW = (
    "follower_episode_allocations follower_episode_resolutions follower_episodes"
    " follower_episode_refs history_projection_boundaries history_capture_state"
    " history_scope_state history_sync_state history_order_checks"
    " follower_order_observations follower_fills follower_cash_flows"
    " user_activity_events user_event_delivery_state"
)
_ACCOUNT_HISTORY_TABLES: tuple[str, ...] = tuple(_HISTORY_TABLES_RAW.split())
_UPSERT_CAPTURE = _sh.upsert_sql(
    "history_capture_state",
    "account_id environment symbol cap_start_ms cap_end_ms last_error updated_at",
    "account_id,environment,symbol",
)
_UPSERT_ORDER_CHECK = _sh.upsert_sql(
    "history_order_checks",
    "account_id environment command_key checked_at outcome",
    "account_id,environment,command_key",
)
_UPSERT_OBSERVATION = (
    f"INSERT INTO follower_order_observations VALUES ({_sh.marks(11)})"
    " ON CONFLICT(account_id,environment,symbol,order_id) DO UPDATE SET"
    " client_order_id=excluded.client_order_id,"
    " command_key=COALESCE(excluded.command_key,follower_order_observations.command_key),"
    " kind=excluded.kind,status=excluded.status,executed_qty=excluded.executed_qty,"
    " avg_price=excluded.avg_price,observed_at=excluded.observed_at"
    " WHERE excluded.observed_at >= follower_order_observations.observed_at"
)


class HistoryRepository(_hc._HistoryCoverageMixin):
    async def capture_state(self, scope: HistoryScope, symbol: str) -> dict | None:
        sql = (
            "SELECT cap_start_ms,cap_end_ms,last_error,updated_at"
            f" FROM history_capture_state WHERE {_WS}"
        )
        row = await self._one(sql, (*scope.key, symbol))
        return dict(row) if row is not None else None

    async def record_capture(
        self,
        scope: HistoryScope,
        symbol: str,
        *,
        start_ms: int | None,
        end_ms: int | None,
        now_ms: int,
        error: str | None = None,
    ) -> None:
        bad_s = start_ms is not None and (type(start_ms) is not int or start_ms < 0)
        bad_e = end_ms is not None and (type(end_ms) is not int or end_ms < 0)
        bad_span = start_ms is not None and end_ms is not None and end_ms < start_ms
        bad_err = error is not None and (not isinstance(error, str) or len(error) > 128)
        ok = not (bad_s or bad_e or bad_span or bad_err) and type(now_ms) is int and now_ms >= 0
        _sh.ensure(ok, "invalid capture checkpoint")
        await self._exec(_UPSERT_CAPTURE, (*scope.key, symbol, start_ms, end_ms, error, now_ms))

    async def fills(
        self, scope: HistoryScope, symbol: str, window: Window | Span
    ) -> list[UserTradeDTO]:
        sql = (
            f"SELECT * FROM follower_fills WHERE {_WS} AND executed_at BETWEEN ? AND ?"
            f" {_FILL_ORDER}"
        )
        rows = await self._all(sql, (*scope.key, symbol, window.start, window.end))
        return [_hc._decode_fill(r) for r in rows]

    async def repair_candidate(self, scope: HistoryScope, now: int) -> dict | None:
        sql = (
            "SELECT c.command_key,c.client_order_id,c.kind,"
            "json_extract(c.payload,'$.symbol') symbol FROM execution_commands c"
            " LEFT JOIN history_order_checks h ON h.account_id=c.account_id"
            " AND h.environment=? AND h.command_key=c.command_key"
            " WHERE c.account_id=? AND c.status IN ('CONFIRMED','SUBMITTED')"
            " AND c.client_order_id IS NOT NULL AND json_valid(c.payload)"
            " AND json_extract(c.payload,'$.symbol') IS NOT NULL"
            " AND NOT EXISTS (SELECT 1 FROM follower_order_observations o"
            " WHERE o.account_id=c.account_id AND o.environment=?"
            " AND o.client_order_id=c.client_order_id"
            " AND o.status IN ('FILLED','CANCELED','EXPIRED','REJECTED'))"
            " AND (h.checked_at IS NULL OR h.checked_at<?)"
            " ORDER BY COALESCE(h.checked_at,0),c.created_at,c.command_key LIMIT 1"
        )
        params = (scope.environment, scope.account_id, scope.environment, now - 300000)
        row = await self._one(sql, params)
        return dict(row) if row is not None else None

    async def reset_account(self, account_id: str, *, environment: str | None = None) -> None:
        _sh.ensure(account_id, "account_id is required")
        _sh.ensure(
            environment in (None, "testnet", "mainnet", "shadow"), "invalid history environment"
        )
        where = "account_id=?" if environment is None else _W
        params: tuple[str, ...] = (
            (account_id,) if environment is None else (account_id, environment)
        )
        del_alias = (
            "DELETE FROM follower_episode_aliases WHERE alias_ref IN ("
            f"SELECT public_ref FROM follower_episode_refs WHERE {where})"
        )
        async with self._db.transaction() as conn:
            await _sh.conn_run(conn, del_alias, params)
            for table in _ACCOUNT_HISTORY_TABLES:
                await _sh.conn_run(conn, f"DELETE FROM {table} WHERE {where}", params)

    async def reset_scope(self, scope: HistoryScope) -> None:
        await self.reset_account(scope.account_id, environment=scope.environment)

    async def proven_order_sources(self, scope: HistoryScope, symbol: str) -> dict[int, str]:
        _sh.ensure(symbol, "order source symbol required")
        sql = (
            "SELECT o.order_id FROM follower_order_observations o"
            " JOIN execution_commands c ON c.account_id=o.account_id"
            " AND c.command_key=o.command_key"
            " JOIN order_links l ON l.account_id=o.account_id"
            " AND l.follower_client_order_id=o.client_order_id"
            " WHERE o.account_id=? AND o.environment=? AND o.symbol=?"
            " AND c.status='CONFIRMED' AND c.kind IN ('MARKET_OPEN','MARKET_CLOSE')"
            " AND o.kind=c.kind AND l.kind=c.kind AND l.trade_id IS NOT NULL"
        )
        sources: dict[int, str] = {}
        for row in await self._all(sql, (*scope.key, symbol)):
            try:
                sources[int(row["order_id"])] = "copy"
            except (TypeError, ValueError):
                continue
        return sources

    async def protection_observations(
        self, scope: HistoryScope, symbol: str, start_ms: int, end_ms: int
    ) -> list[dict]:
        _sh.ensure(symbol, "protection symbol required")
        _sh.check_range(start_ms, end_ms, "protection window must be a valid range")
        sql = (
            "SELECT order_id,client_order_id,command_key,kind,status,observed_at"
            f" FROM follower_order_observations WHERE {_WS}"
            " AND kind IN ('PLACE_STOP','PLACE_TP','CANCEL_ORDER')"
            " AND observed_at BETWEEN ? AND ? ORDER BY observed_at, order_id"
        )
        return [dict(r) for r in await self._all(sql, (*scope.key, symbol, start_ms, end_ms))]

    async def latest_protection_places(
        self, scope: HistoryScope, symbol: str, before_ms: int
    ) -> list[dict]:
        ok = bool(symbol) and type(before_ms) is int and before_ms >= 0
        _sh.ensure(ok, "protection baseline requires a symbol and time")
        leg = (
            "CASE WHEN json_valid(c.payload) THEN COALESCE(NULLIF(UPPER(TRIM("
            "json_extract(c.payload,'$.positionSide'))),''),'BOTH') ELSE 'BOTH' END"
        )
        sql = (
            "SELECT order_id,client_order_id,command_key,kind,status,observed_at,leg FROM ("
            "SELECT o.order_id,o.client_order_id,o.command_key,o.kind,o.status,o.observed_at,"
            f"{leg} AS leg, ROW_NUMBER() OVER (PARTITION BY o.kind,{leg}"
            " ORDER BY o.observed_at DESC, o.order_id DESC) AS rn"
            " FROM follower_order_observations o"
            " LEFT JOIN execution_commands c ON c.command_key=o.command_key"
            " WHERE o.account_id=? AND o.environment=? AND o.symbol=?"
            " AND o.kind IN ('PLACE_STOP','PLACE_TP') AND o.observed_at < ?) WHERE rn=1"
        )
        return [dict(r) for r in await self._all(sql, (*scope.key, symbol, before_ms))]

    async def protection_canceled_before(
        self, scope: HistoryScope, symbol: str, replaced_coid: str, before_ms: int
    ) -> bool:
        ok = bool(symbol and replaced_coid) and type(before_ms) is int and before_ms >= 0
        _sh.ensure(ok, "cancel check requires a symbol, order id and time")
        obs_sql = (
            "SELECT 1 FROM follower_order_observations o JOIN execution_commands c"
            " ON c.account_id=o.account_id AND c.command_key=o.command_key"
            " WHERE o.account_id=? AND o.environment=? AND o.symbol=?"
            " AND o.kind='CANCEL_ORDER' AND o.observed_at < ? AND c.status='CONFIRMED'"
            " AND json_valid(c.payload) AND json_extract(c.payload,'$.origClientOrderId')=?"
            " LIMIT 1"
        )
        if await self._one(obs_sql, (*scope.key, symbol, before_ms, replaced_coid)):
            return True
        cmd_sql = (
            "SELECT created_at FROM execution_commands"
            " WHERE account_id=? AND kind='CANCEL_ORDER' AND status='CONFIRMED'"
            " AND json_valid(payload) AND json_extract(payload,'$.origClientOrderId')=?"
            " AND json_extract(payload,'$.symbol')=?"
        )
        for c in await self._all(cmd_sql, (scope.account_id, replaced_coid, symbol)):
            raw = c["created_at"]
            dt = as_utc_datetime(raw) if isinstance(raw, str) and raw else None
            if dt is None or int(dt.timestamp() * 1000) < before_ms:
                return True
        return False

    async def record_order_check(
        self, scope: HistoryScope, command_key: str, checked_at: int, *, found: bool
    ) -> None:
        outcome = "observed" if found else "not_found"
        await self._exec(_UPSERT_ORDER_CHECK, (*scope.key, command_key, checked_at, outcome))

    async def observe_order(
        self,
        scope: HistoryScope,
        order: OrderDTO,
        *,
        kind: str,
        command_key: str | None,
        observed_at: int,
    ) -> None:
        obs_id = f"cancel:{order.order_id}" if kind == "CANCEL_ORDER" else str(order.order_id)
        head = (*scope.key, order.symbol, obs_id, order.client_order_id, command_key)
        eq, ap = _decimal_text(order.executed_qty), _decimal_text(order.avg_price)
        await self._exec(_UPSERT_OBSERVATION, (*head, kind, order.status, eq, ap, observed_at))

    async def _pair_rows(
        self,
        scope: HistoryScope,
        keys: Sequence[tuple[str, str]],
        label: str,
        prefix: str,
        tail: str,
    ) -> list:
        wanted = tuple(keys)
        ok = all(isinstance(s, str) and s and isinstance(t, str) and t for s, t in wanted)
        _sh.ensure(ok, f"{label} keys must be nonempty symbol and trade id strings")
        _sh.ensure(len(set(wanted)) == len(wanted), f"{label} keys must be unique")
        if not wanted:
            return []
        pairs = ",".join("(?,?)" for _ in wanted)
        sql = f"{prefix} WHERE {_W} AND (symbol,exchange_trade_id) IN ({pairs}) {tail}"
        return await self._all(sql, (*scope.key, *(v for k in wanted for v in k)))

    async def fills_by_trade_ids(
        self, scope: HistoryScope, keys: Sequence[tuple[str, str]]
    ) -> list[UserTradeDTO]:
        rows = await self._pair_rows(
            scope, keys, "fill", "SELECT * FROM follower_fills", _FILL_ORDER
        )
        return [_hc._decode_fill(row) for row in rows]

    async def cashflows_span_for_trades(
        self, scope: HistoryScope, trade_ids: Sequence[str]
    ) -> tuple[int, int] | None:
        wanted = tuple(dict.fromkeys(str(t) for t in trade_ids if str(t)))
        if not wanted:
            return None
        sql = (
            "SELECT MIN(occurred_at) AS lo, MAX(occurred_at) AS hi FROM follower_cash_flows"
            f" WHERE {_W} AND exchange_trade_id IN ({_sh.marks(len(wanted))})"
        )
        row = await self._one(sql, (*scope.key, *wanted))
        if row is None or row["lo"] is None or row["hi"] is None:
            return None
        return (int(row["lo"]), int(row["hi"]))

    async def cashflows_for_symbols(
        self,
        scope: HistoryScope,
        symbols: Sequence[str],
        *,
        start_ms: int | None = None,
        end_ms: int | None = None,
    ) -> list[IncomeDTO]:
        wanted = tuple(symbols)
        if not wanted:
            return []
        ok = all(isinstance(s, str) and s for s in wanted)
        _sh.ensure(ok, "cashflow symbols must be nonempty strings")
        _sh.ensure(len(set(wanted)) == len(wanted), "cashflow symbols must be unique")
        sym_in = f"(symbol IN ({_sh.marks(len(wanted))}) OR symbol='')"
        clauses, params = ["account_id=?", "environment=?", sym_in], [*scope.key, *wanted]
        _bound_span(clauses, params, "occurred_at", start_ms, end_ms)
        sql = (
            f"SELECT * FROM follower_cash_flows WHERE {' AND '.join(clauses)}"
            " ORDER BY occurred_at, income_type, tran_id"
        )
        return [_hc._decode_income(r) for r in await self._all(sql, tuple(params))]

    async def sibling_refs(
        self, scope: HistoryScope, keys: Sequence[tuple[str, str]]
    ) -> tuple[str, ...]:
        sel = "SELECT DISTINCT trade_ref FROM follower_episode_allocations"
        rows = await self._pair_rows(scope, keys, "allocation", sel, "ORDER BY trade_ref")
        return tuple(str(row["trade_ref"]) for row in rows)

    async def builder_policy(self, scope: HistoryScope) -> str:
        sql = "SELECT identity_source, builder_fee_policy FROM accounts WHERE id=?"
        if (row := await self._one(sql, (scope.account_id,))) is None:
            return "unknown"
        try:
            source = str(row["identity_source"] or "direct").strip().lower()
            if source == "direct":
                return "included_in_commission"
            parts = (
                str(row["builder_fee_policy"] or "").strip().split(":")
                if source == "builder"
                else []
            )
        except (TypeError, ValueError, AttributeError, IndexError):
            return "unknown"
        ok = len(parts) == 3 and parts[:2] == ["included_in_commission", scope.environment]
        return parts[0] if ok else "unknown"
