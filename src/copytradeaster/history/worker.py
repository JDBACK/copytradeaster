"""Single serial history worker with bounded steps and per-stream failure isolation."""

from __future__ import annotations

import asyncio
import contextlib
import time
from collections.abc import Awaitable, Callable
from dataclasses import dataclass

from copytradeaster.history.models import ImportDelta
from copytradeaster.history.reader import Window
from copytradeaster.history.sync import HistorySynchronizer
from copytradeaster.logging_utils import get_logger, safe_fragment
from copytradeaster.storage.history import HistoryScope

log = get_logger(__name__)
_REASONS = (
    ("fill coverage has a gap", "coverage_gap"),
    ("import window is still incomplete", "import_incomplete"),
    ("no complete coverage", "no_complete_coverage"),
    ("no provable coverage", "no_provable_coverage"),
    ("projected quantity differs", "quantity_mismatch"),
    ("disagrees with ending snapshot", "snapshot_mismatch"),
    ("boundary", "boundary_error"),
)


@dataclass(frozen=True, slots=True)
class HistoryJob:
    scope: HistoryScope
    symbol: str | None
    repair: bool = False
    capture: bool = False


class HistoryWorker:
    def __init__(
        self,
        discover: Callable[[], Awaitable[list[HistoryJob]]],
        synchronizer: Callable[[HistoryScope], HistorySynchronizer],
        capture: Callable[[HistoryScope, str], Awaitable[bool]] | None = None,
        on_change: Callable[[HistoryScope], None] | None = None,
        *,
        interval: float = 5.0,
        clock_ms: Callable[[], int] | None = None,
    ) -> None:
        if interval <= 0:
            raise ValueError("history interval must be positive")
        self._discover, self._synchronizer, self._capture = discover, synchronizer, capture
        self._on_change, self._interval = on_change, interval
        self._clock = clock_ms or (lambda: int(time.time() * 1000))
        self._task: asyncio.Task | None = None
        self._last_job: HistoryJob | None = None
        self._failures: dict[HistoryJob, tuple[int, int]] = {}
        self._dirty_import: set[tuple[str, str, str]] = set()
        self._dirty_income: set[tuple[str, str]] = set()
        self._dirty_capture: set[tuple[str, str, str]] = set()
        self._sync_requests = self._snapshot_requests = self._capture_runs = 0

    def stats(self) -> dict[str, int]:
        return {
            "sync_requests": self._sync_requests,
            "snapshot_requests": self._snapshot_requests,
            "capture_runs": self._capture_runs,
            "requests_total": self._sync_requests + self._snapshot_requests,
        }

    def note_snapshot_request(self) -> None:
        self._snapshot_requests += 1

    def mark_dirty(self, scope: HistoryScope, symbol: str) -> None:
        """Prioritize fills (0) -> income (1) -> capture (2) for one account-symbol."""
        if symbol:
            sk = (scope.account_id, scope.environment)
            self._dirty_import.add((*sk, symbol))
            self._dirty_income.add(sk)
            self._dirty_capture.add((*sk, symbol))

    async def start(self) -> None:
        if self._task is None:
            self._task = asyncio.create_task(self._run(), name="follower-history")

    async def stop(self) -> None:
        task, self._task = self._task, None
        if task is not None:
            task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await task

    def _priority(self, job: HistoryJob) -> int:
        sk = (job.scope.account_id, job.scope.environment)
        if job.repair:
            return 3
        if job.capture:
            return 2 if job.symbol and (*sk, job.symbol) in self._dirty_capture else 3
        if job.symbol is None:
            return 1 if sk in self._dirty_income else 3
        return 0 if (*sk, job.symbol) in self._dirty_import else 3

    async def run_once(self) -> None:
        jobs = list(dict.fromkeys(await self._discover()))
        cur, known = set(jobs), {(j.scope.account_id, j.scope.environment) for j in jobs}
        self._failures = {j: v for j, v in self._failures.items() if j in cur}
        self._dirty_import = {k for k in self._dirty_import if k[:2] in known}
        self._dirty_income = {k for k in self._dirty_income if k in known}
        self._dirty_capture = {k for k in self._dirty_capture if k[:2] in known}
        if self._last_job in jobs:
            i = jobs.index(self._last_job) + 1
            jobs = jobs[i:] + jobs[:i]
        now = self._clock()
        win = Window(max(0, now - 7 * 86400000), now)
        for job in sorted(jobs, key=self._priority):
            fails, retry_at = self._failures.get(job, (0, 0))
            if now < retry_at:
                continue
            self._last_job = job
            sk = (job.scope.account_id, job.scope.environment)
            key = (*sk, job.symbol or "")
            try:
                if job.capture:
                    if self._capture is None:
                        raise ValueError("capture job without capture wiring")
                    published = await self._capture(job.scope, job.symbol or "")
                    self._capture_runs += 1
                    if not published:
                        continue
                    self._dirty_capture.discard(key)
                    self._publish_change(job.scope)
                elif job.repair:
                    await self._synchronizer(job.scope).repair_order(job.scope)
                elif job.symbol is None:
                    dirty = sk in self._dirty_income
                    await self._synchronizer(job.scope).sync_income(
                        job.scope, win, request_budget=1
                    )
                    self._dirty_income.discard(sk)
                    if dirty:
                        self._publish_change(job.scope)
                else:
                    delta = await self._synchronizer(job.scope).sync_fills(
                        job.scope, job.symbol, win, request_budget=1
                    )
                    self._dirty_import.discard(key)
                    if isinstance(delta, ImportDelta):
                        self._sync_requests += delta.requests
                        if delta.inserted_count > 0 or delta.coverage_changed:
                            self._dirty_income.add(sk)
                            self._dirty_capture.add(key)
                            self._publish_change(job.scope)
                self._failures.pop(job, None)
            except Exception as exc:
                c = min(fails + 1, 8)
                self._failures[job] = (c, now + min(300000, 5000 * 2**c))
                tag = (
                    "income"
                    if job.symbol is None
                    else (f"capture:{job.symbol}" if job.capture else "fills")
                )
                raw, fb = str(exc).lower(), safe_fragment(type(exc).__name__, "error", limit=64)
                rsn = next((code for needle, code in _REASONS if needle in raw), fb)
                msg = "history sync failed account_id=%s stream=%s error=%s reason=%s"
                log.warning(msg, job.scope.account_id, tag, type(exc).__name__, rsn)
            return

    def _publish_change(self, scope: HistoryScope) -> None:
        if self._on_change is not None:
            try:
                self._on_change(scope)
            except Exception:
                log.warning("history live hint failed account_id=%s", scope.account_id)

    async def _run(self) -> None:
        while True:
            try:
                await self.run_once()
            except Exception:
                log.warning("history discovery unavailable")
            await asyncio.sleep(self._interval)
