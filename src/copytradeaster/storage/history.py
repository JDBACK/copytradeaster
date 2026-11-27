"""Atomic follower facts and import coverage, isolated by account/environment.

Canonical history is retained without TTL. Repeated identical facts are no-ops;
a conflicting exchange identity aborts the batch instead of silently changing
financial history. Projection and user events will share this transaction path.
"""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass
from datetime import UTC, datetime

import aiosqlite

from copytradeaster.aster.models import IncomeDTO, OrderDTO, UserTradeDTO
from copytradeaster.domain.models import format_money as _decimal_text
from copytradeaster.history.models import ImportDelta
from copytradeaster.history.reader import Span, Window, WindowRead
from copytradeaster.storage.database import Database


class HistoryConflictError(ValueError):
    """The same exchange identity arrived with different canonical facts."""


@dataclass(frozen=True, slots=True)
class HistoryScope:
    account_id: str
    environment: str

    def __post_init__(self) -> None:
        if not self.account_id or self.environment not in {"testnet", "mainnet", "shadow"}:
            raise ValueError("invalid history scope")


class HistoryRepository:
    def __init__(self, db: Database) -> None:
        self._db = db

    async def commit_fills(
        self,
        scope: HistoryScope,
        symbol: str,
        window: Window,
        result: WindowRead[UserTradeDTO],
        *,
        checked_at: int,
    ) -> ImportDelta:
        """Store one import batch and report what actually changed.

        The facts revision bumps inside the same transaction whenever new
        facts land or coverage newly completes; a repeat import of identical
        evidence returns ``inserted_count == 0`` and ``coverage_changed ==
        False`` so replay can stand down.
        """
        if not symbol or any(row.symbol != symbol for row in result.rows):
            raise ValueError("fill symbol mismatch")
        self._validate_result(window, result)
        async with self._db.transaction() as conn:
            before = await _complete_intervals(conn, scope, "fills", symbol)
            batch = []
            for row in result.rows:
                values = (
                    scope.account_id,
                    scope.environment,
                    symbol,
                    str(row.trade_id),
                    str(row.order_id),
                    row.side.value,
                    row.position_side.value,
                    _decimal_text(row.qty),
                    _decimal_text(row.price),
                    _decimal_text(row.quote_qty),
                    _decimal_text(row.realized_pnl),
                    _decimal_text(row.commission),
                    row.commission_asset,
                    row.time,
                )
                batch.append(values)
            inserted = await _insert_facts(
                conn,
                "follower_fills",
                ("account_id", "environment", "symbol", "exchange_trade_id"),
                batch,
            )
            await self._commit_windows(conn, scope, "fills", symbol, window, result, checked_at)
            after = await _complete_intervals(conn, scope, "fills", symbol)
            changed_from = min((row.time for row in result.rows), default=None)
            coverage_changed = before != after
            coverage_from = _coverage_change_start(before, after)
            dirty_from = _earliest(changed_from if inserted > 0 else None, coverage_from)
            revision, pending_from = await _bump_scope_revision(
                conn, scope, symbol, checked_at, dirty_from_ms=dirty_from
            )
            states = await conn.execute(
                "SELECT MAX(end_ms) FROM history_sync_state WHERE account_id=? "
                "AND environment=? AND stream='fills' AND symbol=? AND state='complete'",
                (scope.account_id, scope.environment, symbol),
            )
            try:
                frontier = await states.fetchone()
            finally:
                await states.close()
            return ImportDelta(
                inserted_count=inserted,
                changed_from_ms=changed_from if inserted > 0 else None,
                coverage_changed=coverage_changed,
                coverage_changed_from_ms=coverage_from,
                verified_through_ms=frontier[0] if frontier and frontier[0] is not None else None,
                facts_revision=revision,
                dirty_from_ms=pending_from,
                requests=result.requests,
            )

    async def facts_revision(self, scope: HistoryScope, symbol: str) -> int:
        """Durable import revision for one scope/symbol; 0 means never imported."""
        row = await self._db.fetchone(
            "SELECT facts_revision FROM history_scope_state "
            "WHERE account_id=? AND environment=? AND symbol=?",
            (scope.account_id, scope.environment, symbol),
        )
        return int(row["facts_revision"]) if row is not None else 0

    async def projection_state(self, scope: HistoryScope, symbol: str) -> tuple[int, int | None]:
        """Current facts revision and earliest unconsumed projection change."""
        row = await self._db.fetchone(
            "SELECT facts_revision,dirty_from_ms FROM history_scope_state "
            "WHERE account_id=? AND environment=? AND symbol=?",
            (scope.account_id, scope.environment, symbol),
        )
        if row is None:
            return 0, None
        dirty = row["dirty_from_ms"]
        return int(row["facts_revision"]), None if dirty is None else int(dirty)

    async def complete_frontier_span(self, scope: HistoryScope, symbol: str) -> Span | None:
        """Latest continuous complete fills interval, which contains the frontier."""
        row = await self._db.fetchone(
            "SELECT start_ms,end_ms FROM history_sync_state WHERE account_id=? "
            "AND environment=? AND stream='fills' AND symbol=? AND state='complete' "
            "ORDER BY end_ms DESC,start_ms DESC LIMIT 1",
            (scope.account_id, scope.environment, symbol),
        )
        return None if row is None else Span(int(row["start_ms"]), int(row["end_ms"]))

    async def commit_income(
        self,
        scope: HistoryScope,
        window: Window,
        result: WindowRead[IncomeDTO],
        *,
        checked_at: int,
    ) -> None:
        self._validate_result(window, result)
        async with self._db.transaction() as conn:
            batch = []
            for row in result.rows:
                values = (
                    scope.account_id,
                    scope.environment,
                    row.income_type,
                    row.tran_id,
                    row.symbol,
                    row.asset,
                    _decimal_text(row.income),
                    row.time,
                    row.trade_id,
                )
                batch.append(values)
            await _insert_facts(
                conn,
                "follower_cash_flows",
                ("account_id", "environment", "income_type", "tran_id"),
                batch,
            )
            await self._commit_windows(conn, scope, "income", "", window, result, checked_at)

    @staticmethod
    def _validate_result(window: Window, result: WindowRead) -> None:
        parts = sorted(result.complete + result.pending + result.saturated, key=lambda w: w.start)
        next_start = window.start
        for part in parts:
            if part.start != next_start or part.end > window.end:
                raise ValueError("coverage must partition requested window")
            next_start = part.end + 1
        if next_start != window.end + 1:
            raise ValueError("coverage must partition requested window")
        known = result.complete + result.saturated
        if any(not any(w.start <= row.time <= w.end for w in known) for row in result.rows):
            raise ValueError("facts outside verified windows")

    @staticmethod
    async def _commit_windows(
        conn: aiosqlite.Connection,
        scope: HistoryScope,
        stream: str,
        symbol: str,
        window: Window,
        result: WindowRead,
        checked_at: int,
    ) -> None:
        # Remove exactly the work item being split; overlapping refresh evidence
        # is kept independently and cannot erase an older verified interval.
        cursor = await conn.execute(
            "DELETE FROM history_sync_state WHERE account_id=? AND environment=? "
            "AND stream=? AND symbol=? AND start_ms=? AND end_ms=?",
            (scope.account_id, scope.environment, stream, symbol, window.start, window.end),
        )
        await cursor.close()
        for state, parts in (
            ("complete", result.complete),
            ("pending", result.pending),
            ("saturated", result.saturated),
        ):
            for part in parts:
                cursor = await conn.execute(
                    "INSERT INTO history_sync_state VALUES (?,?,?,?,?,?,?,?) "
                    "ON CONFLICT(account_id,environment,stream,symbol,start_ms,end_ms) "
                    "DO UPDATE SET state=excluded.state,checked_at=excluded.checked_at",
                    (
                        scope.account_id,
                        scope.environment,
                        stream,
                        symbol,
                        part.start,
                        part.end,
                        state,
                        checked_at if state != "pending" else None,
                    ),
                )
                await cursor.close()

        await _compact_coverage(conn, scope, stream, symbol)

    async def windows(
        self,
        scope: HistoryScope,
        stream: str,
        symbol: str,
        *,
        start_ms: int | None = None,
        end_ms: int | None = None,
    ) -> list:
        """Sync windows for one stream, optionally only those overlapping a range.

        ``start_ms``/``end_ms`` bound the *overlap* (a window touching the range
        at either edge is returned), which is what a coverage proof over that
        range needs; both default to unbounded so existing callers keep the full
        per-symbol history.
        """
        clauses = ["account_id=?", "environment=?", "stream=?", "symbol=?"]
        params: list[object] = [scope.account_id, scope.environment, stream, symbol]
        _bound_overlap(clauses, params, start_ms, end_ms)
        return await self._db.fetchall(
            "SELECT start_ms,end_ms,state,checked_at FROM history_sync_state "
            f"WHERE {' AND '.join(clauses)} ORDER BY start_ms",
            tuple(params),
        )

    async def capture_state(self, scope: HistoryScope, symbol: str) -> dict | None:
        """Newest fully published window end per symbol; None means never."""
        row = await self._db.fetchone(
            "SELECT cap_start_ms,cap_end_ms,last_error,updated_at FROM history_capture_state "
            "WHERE account_id=? AND environment=? AND symbol=?",
            (scope.account_id, scope.environment, symbol),
        )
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
        """Replace the publication frontier; dumb put, policy lives in capture."""
        if (
            (start_ms is not None and (type(start_ms) is not int or start_ms < 0))
            or (end_ms is not None and (type(end_ms) is not int or end_ms < 0))
            or (start_ms is not None and end_ms is not None and end_ms < start_ms)
            or type(now_ms) is not int
            or now_ms < 0
            or (error is not None and (not isinstance(error, str) or len(error) > 128))
        ):
            raise ValueError("invalid capture checkpoint")
        await self._db.execute_write(
            "INSERT INTO history_capture_state VALUES (?,?,?,?,?,?,?) "
            "ON CONFLICT(account_id,environment,symbol) DO UPDATE SET "
            "cap_start_ms=excluded.cap_start_ms,cap_end_ms=excluded.cap_end_ms,"
            "last_error=excluded.last_error,updated_at=excluded.updated_at",
            (scope.account_id, scope.environment, symbol, start_ms, end_ms, error, now_ms),
        )

    async def fills(
        self, scope: HistoryScope, symbol: str, window: Window | Span
    ) -> list[UserTradeDTO]:
        rows = await self._db.fetchall(
            "SELECT * FROM follower_fills WHERE account_id=? AND environment=? AND symbol=? "
            "AND executed_at BETWEEN ? AND ? ORDER BY executed_at, length(exchange_trade_id), "
            "exchange_trade_id",
            (scope.account_id, scope.environment, symbol, window.start, window.end),
        )
        return [
            UserTradeDTO(
                id=int(row["exchange_trade_id"]),
                orderId=int(row["order_id"]),
                symbol=row["symbol"],
                side=row["side"],
                positionSide=row["position_side"],
                qty=row["qty"],
                price=row["price"],
                quoteQty=row["quote_qty"],
                realizedPnl=row["realized_pnl"],
                commission=row["commission"],
                commissionAsset=row["commission_asset"],
                time=row["executed_at"],
            )
            for row in rows
        ]

    async def repair_candidate(self, scope: HistoryScope, now: int) -> dict | None:
        row = await self._db.fetchone(
            "SELECT c.command_key,c.client_order_id,c.kind,"
            "json_extract(c.payload,'$.symbol') symbol "
            "FROM execution_commands c LEFT JOIN history_order_checks h ON "
            "h.account_id=c.account_id AND h.environment=? AND h.command_key=c.command_key "
            "WHERE c.account_id=? AND c.status IN ('CONFIRMED','SUBMITTED') "
            "AND c.client_order_id IS NOT NULL AND json_valid(c.payload) "
            "AND json_extract(c.payload,'$.symbol') IS NOT NULL "
            "AND NOT EXISTS ("
            "SELECT 1 FROM follower_order_observations o "
            "WHERE o.account_id=c.account_id AND o.environment=? "
            "AND o.client_order_id=c.client_order_id "
            "AND o.status IN ('FILLED','CANCELED','EXPIRED','REJECTED')"
            ") "
            "AND (h.checked_at IS NULL OR h.checked_at<?) "
            "ORDER BY COALESCE(h.checked_at,0),c.created_at,c.command_key LIMIT 1",
            (scope.environment, scope.account_id, scope.environment, now - 300000),
        )
        return dict(row) if row is not None else None

    async def coverage_from(self, scope: HistoryScope) -> int | None:
        """Earliest verified fill coverage; None means nothing proven yet."""
        row = await self._db.fetchone(
            "SELECT MIN(start_ms) AS start_ms FROM history_sync_state"
            " WHERE account_id=? AND environment=? AND stream='fills' AND state='complete'",
            (scope.account_id, scope.environment),
        )
        return None if row is None or row["start_ms"] is None else int(row["start_ms"])

    async def coverage_complete(
        self,
        scope: HistoryScope,
        *,
        symbol: str | None = None,
        required_symbols: Sequence[str] = (),
    ) -> bool:
        """Whether verified fills coverage is non-empty and contiguous without gaps."""
        clauses = ["account_id=?", "environment=?", "stream='fills'"]
        params: list[object] = [scope.account_id, scope.environment]
        if symbol is not None:
            clauses.append("symbol=?")
            params.append(symbol)
        rows = await self._db.fetchall(
            "SELECT symbol, start_ms, end_ms, state FROM history_sync_state "
            f"WHERE {' AND '.join(clauses)} ORDER BY symbol, start_ms, end_ms",
            tuple(params),
        )
        if not rows:
            return False
        by_symbol: dict[str, list[tuple[int, int]]] = {}
        for row in rows:
            if str(row["state"]) != "complete":
                return False
            start = int(row["start_ms"])
            end = int(row["end_ms"])
            if end < start:
                return False
            by_symbol.setdefault(str(row["symbol"]), []).append((start, end))
        if not by_symbol:
            return False
        for req in required_symbols:
            if req not in by_symbol:
                return False
        for intervals in by_symbol.values():
            intervals.sort()
            _, cur_end = intervals[0]
            for start, end in intervals[1:]:
                if start > cur_end + 1:
                    return False
                cur_end = max(cur_end, end)
        return True

    async def reset_account(self, account_id: str, *, environment: str | None = None) -> None:
        """Clear durable history projection/sync rows for an account on wallet swap.

        When an operator wipes an account and binds a new wallet address,
        retaining old wallet boundaries/fills under the same ``account_id``
        causes permanent reconciliation deadlocks.
        """
        if not account_id:
            raise ValueError("account_id is required")
        if environment is not None and environment not in {"testnet", "mainnet", "shadow"}:
            raise ValueError("invalid history environment")
        async with self._db.transaction() as conn:
            if environment is None:
                alias_cur = await conn.execute(
                    "DELETE FROM follower_episode_aliases WHERE alias_ref IN ("
                    "SELECT public_ref FROM follower_episode_refs WHERE account_id=?"
                    ")",
                    (account_id,),
                )
                await alias_cur.close()
                for table in _ACCOUNT_HISTORY_TABLES:
                    cur = await conn.execute(
                        f"DELETE FROM {table} WHERE account_id=?", (account_id,)
                    )
                    await cur.close()
            else:
                alias_cur = await conn.execute(
                    "DELETE FROM follower_episode_aliases WHERE alias_ref IN ("
                    "SELECT public_ref FROM follower_episode_refs "
                    "WHERE account_id=? AND environment=?"
                    ")",
                    (account_id, environment),
                )
                await alias_cur.close()
                for table in _ACCOUNT_HISTORY_TABLES:
                    cur = await conn.execute(
                        f"DELETE FROM {table} WHERE account_id=? AND environment=?",
                        (account_id, environment),
                    )
                    await cur.close()

    async def reset_scope(self, scope: HistoryScope) -> None:
        """Clear durable history rows for a single ``(account_id, environment)`` scope."""
        await self.reset_account(scope.account_id, environment=scope.environment)

    async def proven_order_sources(self, scope: HistoryScope, symbol: str) -> dict[int, str]:
        """Exchange order ids proven to be copy-driven, from durable links.

        A fill order counts as ``copy`` only when three durable rows agree:
        an order observation, a CONFIRMED entry/exit command under the same
        command key, and an order link with a non-null master trade id under
        the same follower client order id. Anything else stays ``unknown``;
        absence of a link never proves an external trade.
        """
        if not symbol:
            raise ValueError("order source symbol required")
        rows = await self._db.fetchall(
            "SELECT o.order_id FROM follower_order_observations o "
            "JOIN execution_commands c ON c.account_id=o.account_id "
            "AND c.command_key=o.command_key "
            "JOIN order_links l ON l.account_id=o.account_id "
            "AND l.follower_client_order_id=o.client_order_id "
            "WHERE o.account_id=? AND o.environment=? AND o.symbol=? "
            "AND c.status='CONFIRMED' AND c.kind IN ('MARKET_OPEN','MARKET_CLOSE') "
            "AND o.kind=c.kind AND l.kind=c.kind AND l.trade_id IS NOT NULL",
            (scope.account_id, scope.environment, symbol),
        )
        sources: dict[int, str] = {}
        for row in rows:
            try:
                order_id = int(row["order_id"])
            except (TypeError, ValueError):
                continue
            sources[order_id] = "copy"
        return sources

    async def protection_observations(
        self, scope: HistoryScope, symbol: str, start_ms: int, end_ms: int
    ) -> list[dict]:
        """Confirmed protection lifecycle rows inside one window, oldest first."""
        if not symbol:
            raise ValueError("protection symbol required")
        if (
            type(start_ms) is not int
            or type(end_ms) is not int
            or start_ms < 0
            or end_ms < start_ms
        ):
            raise ValueError("protection window must be a valid range")
        rows = await self._db.fetchall(
            "SELECT order_id,client_order_id,command_key,kind,status,observed_at "
            "FROM follower_order_observations "
            "WHERE account_id=? AND environment=? AND symbol=? "
            "AND kind IN ('PLACE_STOP','PLACE_TP','CANCEL_ORDER') "
            "AND observed_at BETWEEN ? AND ? ORDER BY observed_at, order_id",
            (scope.account_id, scope.environment, symbol, start_ms, end_ms),
        )
        return [dict(row) for row in rows]

    async def latest_protection_places(
        self, scope: HistoryScope, symbol: str, before_ms: int
    ) -> list[dict]:
        """Newest stop/take-profit placement per leg and slot before a time.

        The partition key is ``(kind, leg)`` with the leg derived from the
        placement *command* payload (``positionSide``, one-way orders
        honestly read as ``BOTH``), never from the mutable observation row
        alone: two legs of the same slot converge independently.
        """
        if not symbol or type(before_ms) is not int or before_ms < 0:
            raise ValueError("protection baseline requires a symbol and time")
        leg = (
            "CASE WHEN json_valid(c.payload) THEN COALESCE(NULLIF(UPPER(TRIM("
            "json_extract(c.payload,'$.positionSide'))),'')"
            ",'BOTH') ELSE 'BOTH' END"
        )
        rows = await self._db.fetchall(
            "SELECT order_id,client_order_id,command_key,kind,status,observed_at,leg FROM ("
            f"SELECT o.order_id,o.client_order_id,o.command_key,o.kind,o.status,o.observed_at,"
            f"{leg} AS leg, ROW_NUMBER() OVER (PARTITION BY o.kind,{leg} "
            "ORDER BY o.observed_at DESC, o.order_id DESC) AS rn "
            "FROM follower_order_observations o "
            "LEFT JOIN execution_commands c ON c.command_key=o.command_key "
            "WHERE o.account_id=? AND o.environment=? AND o.symbol=? "
            "AND o.kind IN ('PLACE_STOP','PLACE_TP') AND o.observed_at < ?) WHERE rn=1",
            (scope.account_id, scope.environment, symbol, before_ms),
        )
        return [dict(row) for row in rows]

    async def protection_canceled_before(
        self, scope: HistoryScope, symbol: str, replaced_coid: str, before_ms: int
    ) -> bool:
        """Whether a confirmed cancel removed one protection order earlier.

        Exchange observations are the first proof; CONFIRMED journal cancel
        commands are the second (an exchange-unknown ``-2011`` confirm writes
        no observation, yet proves the order no longer rests). A proven
        cancel with an unreadable journal time excludes the slot rather than
        risking a stale baseline claim.
        """
        if not symbol or not replaced_coid or type(before_ms) is not int or before_ms < 0:
            raise ValueError("cancel check requires a symbol, order id and time")
        row = await self._db.fetchone(
            "SELECT 1 FROM follower_order_observations o JOIN execution_commands c "
            "ON c.account_id=o.account_id AND c.command_key=o.command_key "
            "WHERE o.account_id=? AND o.environment=? AND o.symbol=? "
            "AND o.kind='CANCEL_ORDER' AND o.observed_at < ? "
            "AND c.status='CONFIRMED' "
            "AND json_valid(c.payload) AND json_extract(c.payload,'$.origClientOrderId')=? "
            "LIMIT 1",
            (scope.account_id, scope.environment, symbol, before_ms, replaced_coid),
        )
        if row is not None:
            return True
        cmds = await self._db.fetchall(
            "SELECT created_at FROM execution_commands "
            "WHERE account_id=? AND kind='CANCEL_ORDER' AND status='CONFIRMED' "
            "AND json_valid(payload) AND json_extract(payload,'$.origClientOrderId')=? "
            "AND json_extract(payload,'$.symbol')=?",
            (scope.account_id, replaced_coid, symbol),
        )
        for cmd in cmds:
            created_ms = _iso_to_ms(cmd["created_at"])
            if created_ms is None or created_ms < before_ms:
                return True
        return False

    async def record_order_check(
        self,
        scope: HistoryScope,
        command_key: str,
        checked_at: int,
        *,
        found: bool,
    ) -> None:
        await self._db.execute_write(
            "INSERT INTO history_order_checks VALUES (?,?,?,?,?) "
            "ON CONFLICT(account_id,environment,command_key) DO UPDATE SET "
            "checked_at=excluded.checked_at,outcome=excluded.outcome",
            (
                scope.account_id,
                scope.environment,
                command_key,
                checked_at,
                "observed" if found else "not_found",
            ),
        )

    async def observe_order(
        self,
        scope: HistoryScope,
        order: OrderDTO,
        *,
        kind: str,
        command_key: str | None,
        observed_at: int,
    ) -> None:
        # Cumulative order values are evidence only, never additive fills.
        # Store CANCEL_ORDER under a distinct key so canceling a replaced stop/TP
        # never overwrites its original PLACE_STOP/PLACE_TP observation row.
        observation_id = (
            f"cancel:{order.order_id}" if kind == "CANCEL_ORDER" else str(order.order_id)
        )
        await self._db.execute_write(
            "INSERT INTO follower_order_observations VALUES (?,?,?,?,?,?,?,?,?,?,?) "
            "ON CONFLICT(account_id,environment,symbol,order_id) DO UPDATE SET "
            "client_order_id=excluded.client_order_id, "
            "command_key=COALESCE(excluded.command_key,follower_order_observations.command_key), "
            "kind=excluded.kind,status=excluded.status,executed_qty=excluded.executed_qty, "
            "avg_price=excluded.avg_price,observed_at=excluded.observed_at "
            "WHERE excluded.observed_at >= follower_order_observations.observed_at",
            (
                scope.account_id,
                scope.environment,
                order.symbol,
                observation_id,
                order.client_order_id,
                command_key,
                kind,
                order.status,
                _decimal_text(order.executed_qty),
                _decimal_text(order.avg_price),
                observed_at,
            ),
        )

    async def fills_by_trade_ids(
        self, scope: HistoryScope, keys: Sequence[tuple[str, str]]
    ) -> list[UserTradeDTO]:
        """Owned fills for exact ``(symbol, exchange_trade_id)`` keys.

        C5 money read (plan §23.6): no time-range or side-only selection, so
        overlapping HEDGE legs never leak and two fills sharing a numeric id
        on different symbols stay distinct. Empty keys return no rows.
        """
        wanted = tuple(keys)
        if not wanted:
            return []
        if any(
            not isinstance(symbol, str) or not symbol or not isinstance(trade, str) or not trade
            for symbol, trade in wanted
        ):
            raise ValueError("fill keys must be nonempty symbol and trade id strings")
        if len(set(wanted)) != len(wanted):
            raise ValueError("fill keys must be unique")
        pairs = ",".join("(?,?)" for _ in wanted)
        params: tuple[object, ...] = (scope.account_id, scope.environment)
        params += tuple(value for key in wanted for value in key)
        rows = await self._db.fetchall(
            "SELECT * FROM follower_fills WHERE account_id=? AND environment=? "
            f"AND (symbol,exchange_trade_id) IN ({pairs}) "
            "ORDER BY executed_at, length(exchange_trade_id), exchange_trade_id",
            params,
        )
        return [
            UserTradeDTO(
                id=int(row["exchange_trade_id"]),
                orderId=int(row["order_id"]),
                symbol=row["symbol"],
                side=row["side"],
                positionSide=row["position_side"],
                qty=row["qty"],
                price=row["price"],
                quoteQty=row["quote_qty"],
                realizedPnl=row["realized_pnl"],
                commission=row["commission"],
                commissionAsset=row["commission_asset"],
                time=row["executed_at"],
            )
            for row in rows
        ]

    async def cashflows_span_for_trades(
        self, scope: HistoryScope, trade_ids: Sequence[str]
    ) -> tuple[int, int] | None:
        """Time span of the cashflows carrying the given exchange trade ids.

        C5 money read (plan §23.6): the accountant matches a fill's commission
        by ``(symbol, trade_id)``, and the exchange stamps that COMMISSION
        flow up to about a second off the fill itself, so no interval around
        the fill is a safe bound. The durable flows that will actually be
        matched define their own span; ``None`` means there is none (the caller
        then keeps its other bounds instead of inventing a limit). Without the
        trade-id index this is one indexed lookup per id.
        """
        wanted = tuple(dict.fromkeys(str(trade) for trade in trade_ids if str(trade)))
        if not wanted:
            return None
        marks = ",".join("?" for _ in wanted)
        row = await self._db.fetchone(
            "SELECT MIN(occurred_at) AS lo, MAX(occurred_at) AS hi FROM follower_cash_flows "
            f"WHERE account_id=? AND environment=? AND exchange_trade_id IN ({marks})",
            (scope.account_id, scope.environment, *wanted),
        )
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
        """Owned cashflows for the requested symbols, oldest first.

        C5 money read (plan §23.6): the canonical signed source for
        commissions, funding and builder flows. Symbol-empty global rows are
        included so no proven flow is silently dropped; callers attribute
        them explicitly and never treat a non-empty response as complete.

        ``start_ms``/``end_ms`` bound ``occurred_at`` for callers that only
        attribute flows inside a known episode span; the default stays
        unbounded so a proof that depends on the whole symbol history keeps it.
        """
        wanted = tuple(symbols)
        if not wanted:
            return []
        if any(not isinstance(symbol, str) or not symbol for symbol in wanted):
            raise ValueError("cashflow symbols must be nonempty strings")
        if len(set(wanted)) != len(wanted):
            raise ValueError("cashflow symbols must be unique")
        marks = ",".join("?" for _ in wanted)
        clauses = [
            "account_id=?",
            "environment=?",
            f"(symbol IN ({marks}) OR symbol='')",
        ]
        params: list[object] = [scope.account_id, scope.environment, *wanted]
        _bound_span(clauses, params, "occurred_at", start_ms, end_ms)
        rows = await self._db.fetchall(
            f"SELECT * FROM follower_cash_flows WHERE {' AND '.join(clauses)} "
            "ORDER BY occurred_at, income_type, tran_id",
            tuple(params),
        )
        return [
            IncomeDTO(
                symbol=row["symbol"],
                incomeType=row["income_type"],
                income=row["amount"],
                asset=row["asset"],
                time=row["occurred_at"],
                tranId=row["tran_id"],
                tradeId=row["exchange_trade_id"],
            )
            for row in rows
        ]

    async def sibling_refs(
        self, scope: HistoryScope, keys: Sequence[tuple[str, str]]
    ) -> tuple[str, ...]:
        """Every episode ref sharing one of the given allocation keys.

        C5 money read (plan §23.6): a shared flip fill loads ALL sibling
        allocations even when the sibling episode sits outside the current
        page, so the signed COMMISSION total splits exactly once.
        """
        wanted = tuple(keys)
        if not wanted:
            return ()
        if any(
            not isinstance(symbol, str) or not symbol or not isinstance(trade, str) or not trade
            for symbol, trade in wanted
        ):
            raise ValueError("allocation keys must be nonempty symbol and trade id strings")
        if len(set(wanted)) != len(wanted):
            raise ValueError("allocation keys must be unique")
        pairs = ",".join("(?,?)" for _ in wanted)
        params: tuple[object, ...] = (scope.account_id, scope.environment)
        params += tuple(value for key in wanted for value in key)
        rows = await self._db.fetchall(
            "SELECT DISTINCT trade_ref FROM follower_episode_allocations "
            "WHERE account_id=? AND environment=? "
            f"AND (symbol,exchange_trade_id) IN ({pairs}) ORDER BY trade_ref",
            params,
        )
        return tuple(str(row["trade_ref"]) for row in rows)

    async def builder_policy(self, scope: HistoryScope) -> str:
        """Durable fee policy for money proof; the cap never becomes an expense.

        C5 money read (plan §23.6): ``direct`` accounts prove
        ``included_in_commission`` (no separate builder flow expected).
        ``builder`` accounts prove it only through the measured stamp written
        by a signed exchange proof — the signed testnet campaign showed the
        Builder fee is charged inside the ordinary COMMISSION flow, so a
        Builder account whose stamp names *this* environment may claim the
        same policy. Everything else stays ``unknown`` and keeps a concrete
        gap instead of an invented zero. Only proven USDT flows count as costs.
        """
        row = await self._db.fetchone(
            "SELECT identity_source, builder_fee_policy FROM accounts WHERE id=?",
            (scope.account_id,),
        )
        if row is None:
            return "unknown"
        try:
            source = str(row["identity_source"] or "direct").strip().lower()
        except (TypeError, ValueError, AttributeError):
            return "unknown"
        if source == "direct":
            return "included_in_commission"
        if source != "builder":
            return "unknown"
        try:
            measured = str(row["builder_fee_policy"] or "").strip()
        except (TypeError, ValueError, AttributeError, IndexError):
            return "unknown"
        parts = measured.split(":")
        if len(parts) != 3:
            return "unknown"
        policy, environment, _measured_at = parts
        if policy != "included_in_commission" or environment != scope.environment:
            return "unknown"
        return policy


def _iso_to_ms(value: object) -> int | None:
    """Journal ISO time as epoch ms; None when unreadable (never invented)."""
    if not isinstance(value, str) or not value:
        return None
    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=UTC)
    return int(parsed.timestamp() * 1000)


_ALLOWED_SPAN_COLUMNS: frozenset[str] = frozenset({"occurred_at"})
_ALLOWED_FACT_TABLES: frozenset[str] = frozenset({"follower_fills", "follower_cash_flows"})
_ALLOWED_FACT_KEY_COLUMNS: frozenset[tuple[str, ...]] = frozenset(
    {
        ("account_id", "environment", "symbol", "exchange_trade_id"),
        ("account_id", "environment", "income_type", "tran_id"),
    }
)
_ACCOUNT_HISTORY_TABLES: tuple[str, ...] = (
    "follower_episode_allocations",
    "follower_episode_resolutions",
    "follower_episodes",
    "follower_episode_refs",
    "history_projection_boundaries",
    "history_capture_state",
    "history_scope_state",
    "history_sync_state",
    "history_order_checks",
    "follower_order_observations",
    "follower_fills",
    "follower_cash_flows",
    "user_activity_events",
    "user_event_delivery_state",
)


def _bound_span(
    clauses: list[str],
    params: list[object],
    column: str,
    start_ms: int | None,
    end_ms: int | None,
) -> None:
    """Append an inclusive ``column`` range for callers that know their span."""
    if column not in _ALLOWED_SPAN_COLUMNS:
        raise ValueError(f"unsupported span column: {column!r}")
    if start_ms is not None:
        clauses.append(f"{column}>=?")
        params.append(int(start_ms))
    if end_ms is not None:
        clauses.append(f"{column}<=?")
        params.append(int(end_ms))


def _bound_overlap(
    clauses: list[str],
    params: list[object],
    start_ms: int | None,
    end_ms: int | None,
) -> None:
    """Append an interval-overlap filter over ``start_ms``/``end_ms`` columns."""
    if start_ms is not None:
        clauses.append("end_ms>=?")
        params.append(int(start_ms))
    if end_ms is not None:
        clauses.append("start_ms<=?")
        params.append(int(end_ms))


async def _complete_intervals(
    conn: aiosqlite.Connection, scope: HistoryScope, stream: str, symbol: str
) -> tuple[tuple[int, int], ...]:
    cursor = await conn.execute(
        "SELECT start_ms,end_ms FROM history_sync_state WHERE account_id=? "
        "AND environment=? AND stream=? AND symbol=? AND state='complete' ORDER BY start_ms",
        (scope.account_id, scope.environment, stream, symbol),
    )
    try:
        rows = await cursor.fetchall()
    finally:
        await cursor.close()
    return tuple((int(row[0]), int(row[1])) for row in rows)


def _new_coverage_start(
    before: tuple[tuple[int, int], ...], after: tuple[tuple[int, int], ...]
) -> int | None:
    """Earliest timestamp newly covered by ``after`` (including filled inner gaps)."""
    earliest: int | None = None
    for start, end in after:
        cursor = start
        for prev_start, prev_end in before:
            if prev_end < cursor:
                continue
            if prev_start > end:
                break
            if prev_start > cursor:
                earliest = cursor if earliest is None else min(earliest, cursor)
                break
            cursor = max(cursor, prev_end + 1)
            if cursor > end:
                break
        if cursor <= end:
            earliest = cursor if earliest is None else min(earliest, cursor)
    return earliest


def _coverage_change_start(
    before: tuple[tuple[int, int], ...], after: tuple[tuple[int, int], ...]
) -> int | None:
    """Earliest timestamp whose complete-coverage truth changed either way."""
    return _earliest(_new_coverage_start(before, after), _new_coverage_start(after, before))


async def _bump_scope_revision(
    conn: aiosqlite.Connection,
    scope: HistoryScope,
    symbol: str,
    checked_at: int,
    *,
    dirty_from_ms: int | None,
) -> tuple[int, int | None]:
    cursor = await conn.execute(
        "SELECT facts_revision,dirty_from_ms FROM history_scope_state "
        "WHERE account_id=? AND environment=? AND symbol=?",
        (scope.account_id, scope.environment, symbol),
    )
    try:
        row = await cursor.fetchone()
    finally:
        await cursor.close()
    revision = int(row[0]) if row is not None else 0
    pending_from = None if row is None or row[1] is None else int(row[1])
    if dirty_from_ms is not None:
        revision += 1
        pending_from = _earliest(pending_from, dirty_from_ms)
        cursor = await conn.execute(
            "INSERT INTO history_scope_state"
            "(account_id,environment,symbol,facts_revision,updated_at,dirty_from_ms) "
            "VALUES (?,?,?,?,?,?) "
            "ON CONFLICT(account_id,environment,symbol) DO UPDATE SET "
            "facts_revision=excluded.facts_revision,updated_at=excluded.updated_at,"
            "dirty_from_ms=excluded.dirty_from_ms",
            (scope.account_id, scope.environment, symbol, revision, checked_at, pending_from),
        )
        await cursor.close()
    return revision, pending_from


def _earliest(*values: int | None) -> int | None:
    present = [value for value in values if value is not None]
    return min(present) if present else None


async def _insert_facts(
    conn: aiosqlite.Connection,
    table: str,
    key_columns: tuple[str, ...],
    rows: list[tuple],
) -> int:
    """Insert new facts only; returns the stored row count."""
    if table not in _ALLOWED_FACT_TABLES:
        raise ValueError(f"unsupported fact table: {table!r}")
    if key_columns not in _ALLOWED_FACT_KEY_COLUMNS:
        raise ValueError(f"unsupported fact key columns: {key_columns!r}")
    # Table/columns are allowlisted internal constants, never transport input.
    # Batch both lookups and inserts to avoid one aiosqlite thread hop per fill.
    inserted = 0
    for offset in range(0, len(rows), 200):
        chunk = rows[offset : offset + 200]
        keyed = {}
        for row in chunk:
            key = row[:4]
            if key in keyed and keyed[key] != row:
                raise HistoryConflictError("conflicting history identity")
            keyed[key] = row
        placeholders = ",".join("(?,?,?,?)" for _ in keyed)
        cursor = await conn.execute(
            f"SELECT * FROM {table} WHERE ({','.join(key_columns)}) IN ({placeholders})",
            tuple(value for key in keyed for value in key),
        )
        try:
            existing = await cursor.fetchall()
        finally:
            await cursor.close()
        for old in existing:
            key = tuple(old)[:4]
            if tuple(old) != keyed[key]:
                raise HistoryConflictError("conflicting history identity")
            del keyed[key]
        if keyed:
            cursor = await conn.executemany(
                f"INSERT INTO {table} VALUES ({','.join('?' for _ in chunk[0])})",
                list(keyed.values()),
            )
            await cursor.close()
            inserted += len(keyed)
    return inserted


async def _compact_coverage(
    conn: aiosqlite.Connection,
    scope: HistoryScope,
    stream: str,
    symbol: str,
) -> None:
    params = (scope.account_id, scope.environment, stream, symbol)
    cursor = await conn.execute(
        "SELECT start_ms,end_ms,checked_at FROM history_sync_state "
        "WHERE account_id=? AND environment=? AND stream=? AND symbol=? "
        "AND state='complete' ORDER BY start_ms",
        params,
    )
    try:
        rows = await cursor.fetchall()
    finally:
        await cursor.close()
    merged: list[list[int]] = []
    for row in rows:
        start, end, checked = tuple(row)
        if merged and start <= merged[-1][1] + 1:
            merged[-1][1] = max(merged[-1][1], end)
            merged[-1][2] = min(merged[-1][2], checked)
        else:
            merged.append([start, end, checked])
    if len(merged) == len(rows):
        return
    cursor = await conn.execute(
        "DELETE FROM history_sync_state WHERE account_id=? AND environment=? "
        "AND stream=? AND symbol=? AND state='complete'",
        params,
    )
    await cursor.close()
    cursor = await conn.executemany(
        "INSERT INTO history_sync_state VALUES (?,?,?,?,?,?,'complete',?)",
        [(*params, start, end, checked) for start, end, checked in merged],
    )
    await cursor.close()
