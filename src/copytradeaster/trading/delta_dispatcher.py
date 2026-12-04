"""Generation-fenced coalescing dispatcher and ingest envelope for master WS deltas."""

from __future__ import annotations

import asyncio
import contextlib
from collections.abc import Awaitable, Callable
from dataclasses import dataclass

from copytradeaster.domain.models import PositionKey, PosSide
from copytradeaster.logging_utils import error_category, get_logger
from copytradeaster.master.projector import MasterDelta, MasterState

log = get_logger(__name__)


@dataclass(frozen=True, slots=True)
class MasterIngestEnvelope:
    raw: dict
    generation: int
    received_at: float


class DeltaDispatcher:
    """Async generation-fenced coalescing dispatcher for master WS deltas."""

    def __init__(self, handler: Callable[[MasterDelta], Awaitable[None]]) -> None:
        self._handler, self._min_generation, self._closed = handler, 0, False
        self._pending: tuple[int, set[str], MasterState] | None = None
        self._worker: asyncio.Task[None] | None = None

    def enqueue(self, delta: MasterDelta) -> None:
        gen = int(getattr(delta.state, "generation", 0))
        if self._closed or gen < self._min_generation:
            return
        syms = set(delta.changed_symbols)
        if self._pending is not None:
            p_gen, p_syms, p_state = self._pending
            if gen < p_gen:
                return
            if gen == p_gen:
                syms |= p_syms
                merged = delta.state
                if delta.state.is_scrolled and delta.state.visible_keys is not None:
                    extra_closed: set[PositionKey] = set()
                    inferred_open = delta.state.open_episode_keys
                    if p_state.is_scrolled and p_state.visible_keys is not None:
                        extra_closed.update(
                            k
                            for k in p_state.visible_keys
                            if k not in delta.state.positions and k not in delta.state.visible_keys
                        )
                    elif not p_state.is_scrolled:
                        if "*" in syms and inferred_open is None:
                            inferred_open = frozenset(p_state.positions) | frozenset(
                                delta.state.positions
                            )
                        for sym in syms:
                            if not sym or sym == "*":
                                continue
                            for side in (PosSide.LONG, PosSide.SHORT, PosSide.BOTH):
                                cand = PositionKey(symbol=sym, pos_side=side)
                                if (
                                    cand not in p_state.positions
                                    and cand not in delta.state.positions
                                    and cand not in delta.state.visible_keys
                                ):
                                    extra_closed.add(cand)
                    if extra_closed or inferred_open != delta.state.open_episode_keys:
                        merged = delta.state.snapshot_copy()
                        if extra_closed:
                            merged.visible_keys = delta.state.visible_keys | frozenset(extra_closed)
                        if inferred_open != delta.state.open_episode_keys:
                            merged.open_episode_keys = inferred_open
                self._pending = (gen, syms, merged)
            else:
                self._pending = (gen, syms, delta.state)
        else:
            self._pending = (gen, syms, delta.state)
        if self._worker is None or self._worker.done():
            self._worker = asyncio.create_task(self._run())

    def fence_generation(self, min_generation: int) -> None:
        self._min_generation = max(self._min_generation, int(min_generation))
        if self._pending is not None and self._pending[0] < self._min_generation:
            self._pending = None

    async def drain_and_fence(
        self, *, min_generation: int | None = None, timeout_s: float = 10.0, close: bool = False
    ) -> None:
        if close:
            self._closed = True
        if min_generation is not None:
            self._min_generation = max(self._min_generation, int(min_generation))
        self._pending = None
        if (worker := self._worker) is None or worker.done():
            return
        try:
            await asyncio.wait_for(asyncio.shield(worker), timeout=timeout_s)
        except TimeoutError:
            worker.cancel()
            with contextlib.suppress(asyncio.CancelledError, Exception):
                await worker

    async def wait_idle(self, *, timeout_s: float = 10.0) -> None:
        """Await completion of all queued and in-flight deltas without dropping pending work."""
        loop = asyncio.get_running_loop()
        deadline = loop.time() + max(timeout_s, 0.01)
        while True:
            worker = self._worker
            if (worker is None or worker.done()) and self._pending is None:
                return
            if worker is None or worker.done():
                if self._closed:
                    return
                self._worker = worker = asyncio.create_task(self._run())
            if (rem := deadline - loop.time()) <= 0:
                raise TimeoutError("timed out waiting for master delta dispatcher")
            await asyncio.wait_for(asyncio.shield(worker), timeout=rem)

    async def _run(self) -> None:
        while self._pending is not None and not self._closed:
            gen, syms, state = self._pending
            self._pending = None
            if gen < self._min_generation:
                continue
            try:
                await self._handler(MasterDelta(changed_symbols=frozenset(syms), state=state))
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                log.error("master delta dispatch failed: %s", error_category(exc))
