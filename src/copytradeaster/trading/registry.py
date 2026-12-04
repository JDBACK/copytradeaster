"""Copy-on-write in-process follower registry (never stores credential material)."""

from __future__ import annotations

import asyncio
from collections.abc import Iterable
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from copytradeaster.trading.coordinator import FollowerRuntime


class FollowerRegistry:
    """Single-process follower registry with lock-free reads and CAS mutations."""

    def __init__(
        self, runtimes: Iterable[FollowerRuntime] = (), *, max_real_followers: int | None = None
    ) -> None:
        self._mutation_lock = asyncio.Lock()
        self._max_real_followers = max_real_followers
        self._by_id: dict[str, FollowerRuntime] = {}
        self._snapshot: tuple[FollowerRuntime, ...] = ()
        self._publish(runtimes)

    async def load_at_boot(self, runtimes: Iterable[FollowerRuntime]) -> None:
        """Replace initial contents before engine update tasks are admitted."""
        async with self._mutation_lock:
            self._publish(runtimes)

    async def locked_snapshot(self) -> tuple[FollowerRuntime, ...]:
        """Return one immutable snapshot serialized with mutations."""
        async with self._mutation_lock:
            return self._snapshot

    def _check_real_cap(self, runtime: FollowerRuntime, *, replacing_real: bool = False) -> None:
        if runtime.execution_mode != "REAL" or replacing_real or self._max_real_followers is None:
            return
        real_count = sum(fr.execution_mode == "REAL" for fr in self._snapshot)
        if real_count >= self._max_real_followers:
            raise ValueError(f"REAL follower cap reached ({self._max_real_followers})")

    def _require_expected(self, account_id: str, expected: FollowerRuntime) -> FollowerRuntime:
        current = self._by_id.get(account_id)
        if current is None:
            raise KeyError(f"follower {account_id!r} is not registered")
        if current is not expected:
            raise RuntimeError(f"follower {account_id!r} changed during lifecycle")
        return current

    async def publish_new(self, runtime: FollowerRuntime) -> None:
        """Publish a follower that is not currently registered."""
        async with self._mutation_lock:
            if runtime.account_id in self._by_id:
                raise ValueError(f"follower {runtime.account_id!r} is already registered")
            self._check_real_cap(runtime)
            self._publish((*self._by_id.values(), runtime))

    async def publish_replacement(
        self, runtime: FollowerRuntime, *, expected: FollowerRuntime
    ) -> FollowerRuntime:
        """Atomically replace ``expected`` with ``runtime`` under CAS."""
        async with self._mutation_lock:
            current = self._require_expected(runtime.account_id, expected)
            self._check_real_cap(runtime, replacing_real=current.execution_mode == "REAL")
            updated = dict(self._by_id)
            updated[runtime.account_id] = runtime
            self._publish(updated.values())
            return current

    async def unpublish(self, account_id: str, *, expected: FollowerRuntime) -> FollowerRuntime:
        """Atomically remove ``expected`` after application-level safety checks."""
        async with self._mutation_lock:
            current = self._require_expected(account_id, expected)
            updated = {k: v for k, v in self._by_id.items() if k != account_id}
            self._publish(updated.values())
            return current

    async def add_or_replace(self, runtime: FollowerRuntime) -> None:
        await self.publish_new(runtime)

    async def remove(self, account_id: str) -> FollowerRuntime | None:
        del account_id
        raise RuntimeError("follower removal requires App.follower_lifecycle()")

    def get(self, account_id: str) -> FollowerRuntime | None:
        return self._by_id.get(account_id)

    def snapshot(self) -> tuple[FollowerRuntime, ...]:
        return self._snapshot

    def __len__(self) -> int:
        return len(self._snapshot)

    def _publish(self, runtimes: Iterable[FollowerRuntime]) -> None:
        materialized = tuple(runtimes)
        by_id = {runtime.account_id: runtime for runtime in materialized}
        if len(by_id) != len(materialized):
            raise ValueError("duplicate follower account_id in registry")
        self._by_id = by_id
        self._snapshot = tuple(by_id[aid] for aid in sorted(by_id))
