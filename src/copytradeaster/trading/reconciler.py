"""Full actual-vs-target sweep per follower (0-command invariant on consistent state)."""

from __future__ import annotations

import asyncio
import time
from collections.abc import Collection, Iterable
from dataclasses import dataclass, field
from itertools import chain

from copytradeaster.logging_utils import error_category, get_logger
from copytradeaster.master.projector import MasterDelta, MasterState
from copytradeaster.trading.coordinator import Coordinator

log = get_logger(__name__)
RECOMPUTE_CONCURRENCY = 16


def build_snapshot_scope(
    *,
    whitelist: Iterable[str],
    master_symbols: Iterable[str],
    episode_symbols: Iterable[str],
    follower_symbols: Iterable[str] = (),
) -> set[str]:
    """Union cheap scope sources into normalized symbols (may be empty)."""
    return {
        s
        for raw in chain(whitelist, master_symbols, episode_symbols, follower_symbols)
        if (s := str(raw or "").strip().upper()) and s != "*"
    }


@dataclass(slots=True)
class ReconcileReport:
    per_account: dict[str, int] = field(default_factory=dict)
    authoritative: bool = True
    failures: dict[str, str] = field(default_factory=dict)


class Reconciler:
    """Runs bounded-parallel actual-vs-target reconciliation sweeps across followers."""

    def __init__(self, coordinator: Coordinator, *, metrics=None) -> None:
        self._coordinator = coordinator
        self._metrics = metrics

    async def reconcile(
        self,
        master_state: MasterState,
        account_ids: list[str] | None = None,
        reason: str = "manual",
        *,
        snapshot_scope: Collection[str] | None = None,
    ) -> ReconcileReport:
        """Sweep every requested follower against the full master state."""
        started = time.monotonic()
        db = getattr(getattr(self._coordinator, "_basis", None), "db", None)
        if callable(sync_external := getattr(db, "sync_external_writes", None)):
            await sync_external()
        report = ReconcileReport(authoritative=not snapshot_scope)
        followers = [
            fr
            for fr in self._coordinator.followers
            if account_ids is None or fr.account_id in account_ids
        ]
        delta = MasterDelta(
            changed_symbols=frozenset(master_state.positions.keys()) | {"*"}, state=master_state
        )
        scoped = (
            {str(s).strip().upper() for s in snapshot_scope if str(s).strip()}
            if snapshot_scope
            else None
        )
        state_fresh = getattr(self._coordinator, "_state_fresh", None)
        master_fresh = state_fresh(master_state) if callable(state_fresh) else None
        semaphore = asyncio.Semaphore(RECOMPUTE_CONCURRENCY)

        async def _run(fr) -> tuple[str, int, str | None]:
            t0 = time.monotonic()
            try:
                async with semaphore:
                    count = await self._coordinator.recompute_follower(
                        fr, delta, snapshot_scope=scoped, master_fresh=master_fresh
                    )
                if count is None or count < 0:
                    return fr.account_id, -1, "generation-not-evaluated"
                return fr.account_id, count, None
            except Exception as exc:
                cat = error_category(exc)
                log.error("reconcile failed for %s: %s", fr.account_id, cat)
                return fr.account_id, -1, cat
            finally:
                if self._metrics is not None:
                    self._metrics.observe_follower(time.monotonic() - t0)

        for aid, count, cat in await asyncio.gather(*(_run(fr) for fr in followers)):
            report.per_account[aid] = count
            if cat is not None:
                report.failures[aid] = cat
        if self._metrics is not None:
            self._metrics.observe_reconcile(time.monotonic() - started)
        log.info("reconciliation (%s): %s", reason, report.per_account)
        return report
