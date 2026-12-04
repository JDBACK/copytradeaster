from __future__ import annotations

import pytest

from copytradeaster.aster.models import IncomeDTO
from copytradeaster.history.backfill import backfill_income
from copytradeaster.history.reader import Window, WindowRead
from copytradeaster.storage.history import HistoryScope
from tests.support.factories import make_income_flow
from tests.unit.history.conftest import DAY, T0

LIVE_FLOOR = T0 - 7 * DAY
SCOPE = HistoryScope("f1", "testnet")


class FakeReader:
    def __init__(self, *, rows_per_window: int = 1, fail_at: int | None = None) -> None:
        self.windows: list[Window] = []
        self.rows_per_window, self.fail_at = rows_per_window, fail_at

    async def income(
        self, account_id: str, win: Window, *, request_budget: int = 8
    ) -> WindowRead[IncomeDTO]:
        self.windows.append(win)
        if self.fail_at is not None and win.start == self.fail_at:
            raise RuntimeError("exchange refused")
        rows = tuple(
            make_income_flow(win.start + i, str(win.start), "-0.01", win.start + i)
            for i in range(self.rows_per_window)
        )
        return WindowRead(rows, (win,), (), (), 1)


class FakeRepository:
    def __init__(self) -> None:
        self.commits: list[tuple[Window, int]] = []

    async def commit_income(self, scope, window, result, *, checked_at: int) -> None:
        self.commits.append((window, len(result.rows)))


class TestIncomeBackfill:
    async def test_windows_chunk_backwards_and_stop_at_the_live_boundary(self) -> None:
        reader, repo = FakeReader(), FakeRepository()
        rep = await backfill_income(
            reader, repo, SCOPE, start_ms=T0 - 21 * DAY, end_ms=T0, now_ms=T0
        )
        assert [w.end for w, _ in repo.commits] == [T0 - 14 * DAY - 1, LIVE_FLOOR - 1]
        assert all(w.end <= LIVE_FLOOR - 1 for w in reader.windows)
        assert rep.stopped_at_ms is None and rep.rows == 2 and rep.requests == 2
        assert (rep.covered_from_ms, rep.covered_to_ms) == (T0 - 21 * DAY, LIVE_FLOOR - 1)

    async def test_a_range_inside_the_live_window_is_refused(self) -> None:
        with pytest.raises(ValueError):
            await backfill_income(
                FakeReader(), FakeRepository(), SCOPE, start_ms=T0 - 3 * DAY, end_ms=T0, now_ms=T0
            )

    async def test_an_exchange_refusal_reports_where_it_stopped(self) -> None:
        reader, repo = FakeReader(fail_at=T0 - 14 * DAY), FakeRepository()
        rep = await backfill_income(
            reader, repo, SCOPE, start_ms=T0 - 21 * DAY, end_ms=T0, now_ms=T0
        )
        assert len(repo.commits) == 1 and rep.stopped_at_ms == T0 - 14 * DAY
        assert rep.reason == "RuntimeError" and rep.covered_to_ms == T0 - 14 * DAY - 1

    async def test_an_incomplete_window_is_retried_instead_of_stranded(self) -> None:
        class PartialReader(FakeReader):
            async def income(self, account_id, win, *, request_budget=8):
                self.windows.append(win)
                half = Window(win.start, win.start + DAY)
                return WindowRead((), (half,), (Window(half.end + 1, win.end),), (), 2)

        repo = FakeRepository()
        rep = await backfill_income(
            PartialReader(), repo, SCOPE, start_ms=T0 - 21 * DAY, end_ms=T0, now_ms=T0
        )
        starts = [w.start for w, _ in repo.commits]
        assert len(starts) > 1 and starts == sorted(starts)
        assert rep.reason == "ValueError" and rep.stopped_at_ms is not None
        assert rep.steps[-1].complete is False

    async def test_the_window_budget_bounds_one_pass(self) -> None:
        repo = FakeRepository()
        rep = await backfill_income(
            FakeReader(), repo, SCOPE, start_ms=T0 - 60 * DAY, end_ms=T0, now_ms=T0, max_windows=3
        )
        assert len(repo.commits) == 3 and rep.stopped_at_ms is None
