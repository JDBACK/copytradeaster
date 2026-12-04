"""Sliding-window rate limiters for Aster V3 request-weight and order budgets."""

from __future__ import annotations

import asyncio
import time
from collections import deque


class SlidingWindowLimiter:
    """Weighted sliding window over `window_s` seconds with FIFO reservation."""

    def __init__(self, limit: int, window_s: float) -> None:
        self._limit, self._window_s, self._used = limit, window_s, 0
        self._events: deque[tuple[float, int]] = deque()
        self._lock = asyncio.Lock()

    async def acquire(self, weight: int = 1) -> None:
        if weight > self._limit:
            raise ValueError(f"requested weight {weight} exceeds limiter limit {self._limit}")
        async with self._lock:
            while True:
                now = time.monotonic()
                while self._events and now - self._events[0][0] >= self._window_s:
                    self._used -= self._events.popleft()[1]
                if self._used + weight <= self._limit:
                    self._events.append((now, weight))
                    self._used += weight
                    return
                await asyncio.sleep(max(self._events[0][0] + self._window_s - now, 0.01))


class RateLimits:
    """IP request-weight and per-account order-rate budgets (60s / 60s / 10s)."""

    def __init__(
        self,
        weight_per_min: int,
        orders_per_min: int,
        orders_per_10s: int,
        *,
        weight_window_s: float = 60.0,
        orders_min_window_s: float = 60.0,
        orders_10s_window_s: float = 10.0,
        metrics=None,
    ) -> None:
        self._request_window = SlidingWindowLimiter(weight_per_min, weight_window_s)
        self._order_specs = (
            (orders_per_min, orders_min_window_s),
            (orders_per_10s, orders_10s_window_s),
        )
        self._order_windows: dict[str, tuple[SlidingWindowLimiter, ...]] = {}
        self._metrics = metrics

    async def acquire_request(self, weight: int) -> None:
        start = time.monotonic()
        await self._request_window.acquire(weight)
        if self._metrics is not None:
            self._metrics.observe_limiter_wait("request", time.monotonic() - start)
            self._metrics.observe_request_weight(weight)

    async def acquire_order(self, account_id: str) -> None:
        start = time.monotonic()
        if (windows := self._order_windows.get(account_id)) is None:
            windows = tuple(SlidingWindowLimiter(lim, win) for lim, win in self._order_specs)
            self._order_windows[account_id] = windows
        for lim in windows:
            await lim.acquire(1)
        if self._metrics is not None:
            self._metrics.observe_limiter_wait("order", time.monotonic() - start)
