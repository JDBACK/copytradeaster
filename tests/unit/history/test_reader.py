from __future__ import annotations

from unittest.mock import AsyncMock

import pytest

from copytradeaster.history.reader import Window, read_windows
from tests.support.factories import make_income_flow


def flow(time: int, id: int):
    return make_income_flow(id, "", "-1", time, sym="", kind="TRANSFER")


class TestHistoryReader:
    async def test_inclusive_split_has_no_holes_or_duplicate_boundary(self):
        facts = [flow(0, 1), flow(1, 2), flow(2, 3), flow(3, 4)]

        async def fetch(w):
            return [r for r in facts if w.start <= r.time <= w.end][:3]

        res = await read_windows(fetch, Window(0, 3), limit=3)
        assert res.rows == tuple(facts) and res.complete == (Window(0, 1), Window(2, 3))
        assert not res.pending and not res.saturated and res.requests == 3

    async def test_budget_preserves_unread_windows_for_restart(self):
        fetch = AsyncMock(return_value=[flow(0, 1), flow(0, 2)])
        res = await read_windows(fetch, Window(0, 9), limit=2, request_budget=1)
        assert res.pending == (Window(0, 4), Window(5, 9)) and res.complete == ()
        assert fetch.await_count == 1

    async def test_saturated_millisecond_is_gap_not_success(self):
        facts = [flow(0, 1), flow(0, 2)]
        res = await read_windows(AsyncMock(return_value=facts), Window(0, 0), limit=2)
        assert res.saturated == (Window(0, 0),) and res.complete == () and res.rows == tuple(facts)

    async def test_empty_window_is_verified_coverage(self):
        res = await read_windows(AsyncMock(return_value=[]), Window(0, 1))
        assert res.complete == (Window(0, 1),)

    async def test_exchange_ignoring_bounds_does_not_advance_coverage(self):
        with pytest.raises(ValueError, match="outside"):
            await read_windows(AsyncMock(return_value=[flow(2, 1)]), Window(0, 1))

    async def test_failure_propagates_to_transaction_owner(self):
        with pytest.raises(TimeoutError):
            await read_windows(AsyncMock(side_effect=TimeoutError), Window(0, 1))
