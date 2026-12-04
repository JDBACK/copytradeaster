"""Bounded inclusive history windows with explicit incomplete coverage."""

from __future__ import annotations

from collections.abc import Awaitable, Callable, Sequence
from dataclasses import dataclass
from typing import Protocol

from copytradeaster.aster.models import IncomeDTO, OrderDTO, UserTradeDTO

_MAX_WINDOW_MS = 7 * 86400000


class HistoryReadClient(Protocol):
    async def query_order(
        self, account_id: str, symbol: str, *, orig_client_order_id: str
    ) -> OrderDTO | None: ...
    async def user_trades(
        self, account_id: str, symbol: str, *, start_time: int, end_time: int, limit: int
    ) -> list[UserTradeDTO]: ...
    async def income_history(
        self, account_id: str, *, start_time: int, end_time: int, limit: int
    ) -> list[IncomeDTO]: ...


def _check_bounds(start: int, end: int, label: str, max_span: int | None = None) -> None:
    if type(start) is not int or type(end) is not int:
        raise ValueError(f"{label} timestamps must be integers")
    if start < 0 or end < start or (max_span is not None and end - start > max_span):
        suffix = " and at most seven days" if max_span is not None else ""
        raise ValueError(f"{label} must be ordered{suffix}")


@dataclass(frozen=True, slots=True)
class Window:
    start: int
    end: int

    def __post_init__(self) -> None:
        _check_bounds(self.start, self.end, "window", _MAX_WINDOW_MS)


@dataclass(frozen=True, slots=True)
class Span:
    start: int
    end: int

    def __post_init__(self) -> None:
        _check_bounds(self.start, self.end, "span")


@dataclass(frozen=True, slots=True)
class WindowRead[T]:
    rows: tuple[T, ...]
    complete: tuple[Window, ...]
    pending: tuple[Window, ...]
    saturated: tuple[Window, ...]
    requests: int


def merge_intervals(intervals: Sequence[tuple[int, int]]) -> list[tuple[int, int]]:
    """Merge adjacent or overlapping inclusive integer intervals."""
    merged: list[list[int]] = []
    for start, end in sorted(intervals):
        if merged and start <= merged[-1][1] + 1:
            merged[-1][1] = max(merged[-1][1], end)
        else:
            merged.append([start, end])
    return [(lo, hi) for lo, hi in merged]


async def read_windows[T: (UserTradeDTO, IncomeDTO)](
    fetch: Callable[[Window], Awaitable[list[T]]],
    window: Window,
    *,
    limit: int = 1000,
    request_budget: int = 8,
) -> WindowRead[T]:
    """Read at most request_budget pages; bisect saturated windows without advancing gaps."""
    if type(limit) is not int or not 1 <= limit <= 1000:
        raise ValueError("invalid page limit")
    if type(request_budget) is not int or not 1 <= request_budget <= 100:
        raise ValueError("invalid request budget")
    pending, complete, saturated, rows, reqs = [window], [], [], [], 0
    while pending and reqs < request_budget:
        cur = pending.pop()
        page = await fetch(cur)
        reqs += 1
        if len(page) > limit or any(not cur.start <= r.time <= cur.end for r in page):
            raise ValueError("history page outside requested bounds")
        if len(page) < limit:
            rows.extend(page)
            complete.append(cur)
        elif cur.start == cur.end:
            # Exchange has no cursor below 1ms; keep facts without marking complete.
            rows.extend(page)
            saturated.append(cur)
        else:
            mid = (cur.start + cur.end) // 2
            pending.extend((Window(mid + 1, cur.end), Window(cur.start, mid)))
    return WindowRead(
        tuple(rows), tuple(complete), tuple(reversed(pending)), tuple(saturated), reqs
    )


class HistoryReader:
    def __init__(self, client: HistoryReadClient) -> None:
        self._client = client

    async def order(self, account_id: str, symbol: str, client_order_id: str) -> OrderDTO | None:
        return await self._client.query_order(
            account_id, symbol, orig_client_order_id=client_order_id
        )

    async def fills(
        self, aid: str, sym: str, window: Window, *, request_budget: int = 8
    ) -> WindowRead[UserTradeDTO]:
        c = self._client
        return await read_windows(
            lambda p: c.user_trades(aid, sym, start_time=p.start, end_time=p.end, limit=1000),
            window,
            request_budget=request_budget,
        )

    async def income(
        self, aid: str, window: Window, *, request_budget: int = 8
    ) -> WindowRead[IncomeDTO]:
        c = self._client
        return await read_windows(
            lambda p: c.income_history(aid, start_time=p.start, end_time=p.end, limit=1000),
            window,
            request_budget=request_budget,
        )
