"""Generation admission barriers and post-fill recompute scheduling mixin for Coordinator."""

from __future__ import annotations

import asyncio
import time
from typing import TYPE_CHECKING

from copytradeaster.domain import models as dm
from copytradeaster.logging_utils import error_category, get_logger, safe_fragment
from copytradeaster.master.projector import MasterDelta, MasterState

if TYPE_CHECKING:
    from copytradeaster.trading.coordinator import Coordinator, FollowerRuntime

log = get_logger(__name__)
_FILL_KINDS = (dm.ActionKind.MARKET_OPEN, dm.ActionKind.MARKET_CLOSE)


class CoordinatorGatesMixin:
    """Concurrency admission barriers and debounced post-fill task lifecycle."""

    def _gen_lock(self: Coordinator) -> asyncio.Lock:
        if (lock := getattr(self, "_generation_admission_lock", None)) is None:
            lock = self._generation_admission_lock = asyncio.Lock()
            self._generation_idle = asyncio.Event()
            self._generation_idle.set()
            self._generation_admission_open, self._active_generations = True, 0
        return lock

    async def _set_postfill_admission(self: Coordinator, open_: bool) -> None:
        if (lock := getattr(self, "_postfill_admission_lock", None)) is None:
            lock = self._postfill_admission_lock = asyncio.Lock()
        async with lock:
            self._postfill_admission_open = open_

    async def close_postfill_admission(self: Coordinator) -> None:
        await self._set_postfill_admission(False)

    async def open_postfill_admission(self: Coordinator) -> None:
        await self._set_postfill_admission(True)

    async def close_generation_admission(self: Coordinator, timeout_s: float = 5.0) -> None:
        if timeout_s <= 0:
            raise ValueError("timeout_s must be positive")
        async with self._gen_lock():
            self._generation_admission_open = False
            if self._active_generations == 0:
                self._generation_idle.set()
            idle = self._generation_idle
        await asyncio.wait_for(idle.wait(), timeout=timeout_s)

    async def open_generation_admission(self: Coordinator) -> None:
        async with self._gen_lock():
            self._generation_admission_open = True

    async def pause_barrier(self: Coordinator, timeout_s: float = 5.0) -> None:
        await self._app_flags.set_flag("allow_new_entries", "false")
        await self.close_generation_admission(timeout_s=timeout_s)

    async def resume_after_pause(self: Coordinator) -> None:
        await self._app_flags.set_flag("allow_new_entries", "true")
        await self.open_generation_admission()

    async def _enter_generation(self: Coordinator) -> bool:
        async with self._gen_lock():
            if not self._generation_admission_open:
                return False
            self._active_generations += 1
            self._generation_idle.clear()
            return True

    async def _leave_generation(self: Coordinator) -> None:
        if (lock := getattr(self, "_generation_admission_lock", None)) is None:
            return
        async with lock:
            self._active_generations = max(0, self._active_generations - 1)
            if self._active_generations == 0:
                self._generation_idle.set()

    async def _schedule_postfill(
        self: Coordinator, aid: str, action: dm.ExecutionAction, debounce_s: float, max_age_s: float
    ) -> None:
        now, last = time.monotonic(), self._last_postfill_recompute.get(aid, 0.0)
        if action.kind not in _FILL_KINDS or now - last < debounce_s:
            return
        self._last_postfill_recompute[aid] = now
        fr, state = self._registry.get(aid), self._last_master_state
        if fr is None or state is None or now - self._last_master_state_at > max_age_s:
            return
        async with self._postfill_admission_lock:
            if self._postfill_admission_open:
                task = asyncio.create_task(self._run_postfill(fr, state, action.symbol))
                self._postfill_tasks.add(task)
                task.add_done_callback(self._postfill_tasks.discard)

    async def _run_postfill(
        self: Coordinator, fr: FollowerRuntime, state: MasterState, symbol: str | None
    ) -> None:
        norm = str(symbol or "").strip().upper()
        default = (
            {s for s in self._snapshot_symbols if s != "*"} or None
            if self._snapshot_symbols
            else None
        )
        tok = self._snapshot_scope.set({norm} if norm else default)
        try:
            await self._executor.wait_until_idle(fr.account_id)
            delta = MasterDelta(frozenset({norm} if norm else {"*"}), state)
            await self._recompute_follower(fr, delta, use_latest_master=True)
        except Exception as exc:
            sa, cat = safe_fragment(fr.account_id), error_category(exc)
            log.warning("post-fill recompute failed %s: %s", sa, cat)
        finally:
            self._snapshot_scope.reset(tok)

    async def drain_postfill_tasks(
        self: Coordinator, timeout_s: float = 5.0, *, close_admission: bool = True
    ) -> None:
        if timeout_s <= 0:
            raise ValueError("timeout_s must be positive")
        if close_admission:
            await self.close_postfill_admission()
        deadline = time.monotonic() + timeout_s
        while self._postfill_tasks:
            tasks, rem = tuple(self._postfill_tasks), deadline - time.monotonic()
            try:
                if rem <= 0:
                    raise TimeoutError
                await asyncio.wait_for(asyncio.gather(*tasks, return_exceptions=True), timeout=rem)
            except TimeoutError:
                for t in tasks:
                    t.cancel()
                await asyncio.gather(*tasks, return_exceptions=True)
                return
