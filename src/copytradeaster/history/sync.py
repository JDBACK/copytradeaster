"""One bounded import step; exchange I/O happens outside the SQLite write lock."""

from __future__ import annotations

import time
from collections.abc import Callable

from copytradeaster.history.models import ImportDelta
from copytradeaster.history.reader import HistoryReader, Span, Window, merge_intervals
from copytradeaster.storage.history import HistoryRepository, HistoryScope

MAX_REQUEST_SPAN_MS = 7 * 86400000


class HistorySynchronizer:
    """Serial history importer; durable pending windows survive restart."""

    def __init__(
        self,
        reader: HistoryReader,
        repository: HistoryRepository,
        *,
        clock_ms: Callable[[], int] | None = None,
    ) -> None:
        self._reader, self._repository = reader, repository
        self._clock_ms = clock_ms or (lambda: int(time.time() * 1000))

    async def repair_order(self, scope: HistoryScope) -> None:
        now = self._clock_ms()
        cand = await self._repository.repair_candidate(scope, now)
        if cand is None:
            return
        order = await self._reader.order(scope.account_id, cand["symbol"], cand["client_order_id"])
        if order is not None:
            if order.symbol != cand["symbol"] or order.client_order_id != cand["client_order_id"]:
                raise ValueError("history order identity mismatch")
            await self._repository.observe_order(
                scope,
                order,
                kind=cand["kind"],
                command_key=cand["command_key"],
                observed_at=order.update_time,
            )
        await self._repository.record_order_check(
            scope, cand["command_key"], now, found=order is not None
        )

    async def sync_fills(
        self, scope: HistoryScope, symbol: str, fallback: Window | Span, *, request_budget: int = 8
    ) -> ImportDelta:
        window = await self._next_window(scope, "fills", symbol, fallback)
        result = await self._reader.fills(
            scope.account_id, symbol, window, request_budget=request_budget
        )
        return await self._repository.commit_fills(
            scope, symbol, window, result, checked_at=self._clock_ms()
        )

    async def sync_income(
        self, scope: HistoryScope, fallback: Window, *, request_budget: int = 2
    ) -> None:
        window = await self._next_window(scope, "income", "", fallback)
        result = await self._reader.income(scope.account_id, window, request_budget=request_budget)
        await self._repository.commit_income(scope, window, result, checked_at=self._clock_ms())

    async def _next_window(
        self, scope: HistoryScope, stream: str, symbol: str, fallback: Window | Span
    ) -> Window:
        states = await self._repository.windows(scope, stream, symbol)
        for row in states:
            if row["state"] == "pending":
                return Window(row["start_ms"], row["end_ms"])
        covered: list[tuple[int, int]] = []
        verified_ends: list[int] = []
        for row in states:
            state, s_ms, e_ms = row["state"], int(row["start_ms"]), int(row["end_ms"])
            if state == "complete":
                verified_ends.append(e_ms)
                covered.append((s_ms, e_ms))
            elif state == "saturated":
                covered.append((s_ms, e_ms))
        cursor = fallback.start
        for c_start, c_end in merge_intervals(covered):
            if c_end < cursor:
                continue
            if c_start > fallback.end:
                break
            if c_start > cursor:
                return Window(cursor, min(fallback.end, c_start - 1, cursor + MAX_REQUEST_SPAN_MS))
            cursor = max(cursor, c_end + 1)
            if cursor > fallback.end:
                break
        if cursor <= fallback.end:
            start = (
                max(fallback.start, cursor - 60001) if cursor > fallback.start else fallback.start
            )
            return Window(start, min(fallback.end, start + MAX_REQUEST_SPAN_MS))
        if verified_ends:
            start = min(fallback.end, max(fallback.start, max(verified_ends) - 60000))
            return Window(max(start, fallback.end - MAX_REQUEST_SPAN_MS), fallback.end)
        return Window(fallback.start, min(fallback.end, fallback.start + MAX_REQUEST_SPAN_MS))
