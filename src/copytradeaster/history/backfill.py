"""Resumable income backfill over explicit 7-day exchange windows."""

from __future__ import annotations

from dataclasses import dataclass

from copytradeaster.history.reader import HistoryReader, Window
from copytradeaster.storage.history import HistoryRepository, HistoryScope

MAX_STEP_MS = 7 * 86400000


@dataclass(frozen=True, slots=True)
class IncomeBackfillStep:
    start_ms: int
    end_ms: int
    rows: int
    requests: int
    complete: bool


@dataclass(frozen=True, slots=True)
class IncomeBackfillReport:
    steps: tuple[IncomeBackfillStep, ...] = ()
    stopped_at_ms: int | None = None
    reason: str | None = None

    @property
    def rows(self) -> int:
        return sum(s.rows for s in self.steps)

    @property
    def requests(self) -> int:
        return sum(s.requests for s in self.steps)

    @property
    def covered_from_ms(self) -> int | None:
        return self.steps[0].start_ms if self.steps else None

    @property
    def covered_to_ms(self) -> int | None:
        return self.steps[-1].end_ms if self.steps else None


async def backfill_income(
    reader: HistoryReader,
    repository: HistoryRepository,
    scope: HistoryScope,
    *,
    start_ms: int,
    end_ms: int,
    now_ms: int,
    request_budget: int = 2,
    max_windows: int = 64,
) -> IncomeBackfillReport:
    """Commit [start_ms, end_ms] oldest-first outside the trailing 7-day live window."""
    if type(start_ms) is not int or type(end_ms) is not int or start_ms < 0 or end_ms < start_ms:
        raise ValueError("income backfill range is invalid")
    if type(max_windows) is not int or max_windows < 1:
        raise ValueError("income backfill window budget must be positive")
    live_floor = now_ms - MAX_STEP_MS
    if start_ms >= live_floor:
        raise ValueError("income backfill range is already inside the live import window")
    end_ms = min(end_ms, live_floor - 1)
    steps: list[IncomeBackfillStep] = []
    cursor, passes = start_ms, 0
    pending = [Window(start_ms, min(start_ms + MAX_STEP_MS - 1, end_ms))]
    while cursor <= end_ms and len(steps) < max_windows:
        win = pending.pop(0)
        passes += 1
        if passes > max_windows * 4:
            return IncomeBackfillReport(tuple(steps), win.start, "window_budget_exhausted")
        try:
            res = await reader.income(scope.account_id, win, request_budget=request_budget)
        except Exception as exc:
            return IncomeBackfillReport(tuple(steps), win.start, type(exc).__name__)
        await repository.commit_income(scope, win, res, checked_at=now_ms)
        ok = not res.pending and not res.saturated
        steps.append(IncomeBackfillStep(win.start, win.end, len(res.rows), res.requests, ok))
        if res.saturated:
            return IncomeBackfillReport(tuple(steps), win.end + 1, "window_saturated")
        if res.pending:
            pending = list(res.pending)
            continue
        cursor = win.end + 1
        if not pending and cursor <= end_ms:
            pending = [Window(cursor, min(cursor + MAX_STEP_MS - 1, end_ms))]
    return IncomeBackfillReport(tuple(steps))
