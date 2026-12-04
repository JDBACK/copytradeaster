"""Generation-fenced coalescing dispatcher and ingest envelope for master WS deltas."""

from __future__ import annotations

import asyncio
import contextlib
from collections.abc import Awaitable, Callable
from dataclasses import dataclass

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
            p_gen, p_syms, _ = self._pending
            if gen < p_gen:
                return
            if gen == p_gen:
                syms |= p_syms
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
