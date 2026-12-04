"""Serial boundary capture: snapshot -> import -> recheck -> publish."""

from __future__ import annotations

import asyncio
import time
from collections.abc import Awaitable, Callable, Mapping
from dataclasses import replace
from typing import Protocol

from copytradeaster.aster.models import PositionDTO
from copytradeaster.domain.models import PosSide
from copytradeaster.history import models as hm
from copytradeaster.history.projection import HistoryProjection
from copytradeaster.history.reader import Span, Window
from copytradeaster.history.reconcile import HistoryReconciliationError
from copytradeaster.history.snapshot import PositionBoundary, infer_starting_seeds
from copytradeaster.history.sync import HistorySynchronizer
from copytradeaster.logging_utils import get_logger, safe_fragment
from copytradeaster.storage.episodes import EpisodeRepository, StoredEpisode
from copytradeaster.storage.events import EventRepository
from copytradeaster.storage.history import HistoryRepository, HistoryScope
from copytradeaster.storage.repositories import CommandRepo

log = get_logger(__name__)
MAX_CAPTURE_SPAN_MS = 7 * 86400000
DEFAULT_HISTORY_RETENTION_MS = 90 * 86400000


class PositionSnapshotClient(Protocol):
    async def position_risk(self, account_id: str, symbol: str) -> list[PositionDTO]: ...


async def read_boundary(
    snapshots: PositionSnapshotClient,
    scope: HistoryScope,
    symbol: str,
    *,
    clock_ms: Callable[[], int] | None = None,
) -> PositionBoundary:
    """Read one authoritative position boundary bracketed by local timestamps."""
    clock = clock_ms or (lambda: int(time.time() * 1000))
    started = clock()
    rows = await snapshots.position_risk(scope.account_id, symbol)
    return PositionBoundary.from_positions(
        symbol, rows, request_started=started, response_received=clock()
    )


class HistoryCapture:
    """Serialize reconciled publication per account/environment/symbol."""

    def __init__(
        self,
        history: HistoryRepository,
        episodes: EpisodeRepository,
        *,
        events: EventRepository | None = None,
        projection: HistoryProjection | None = None,
        commands: CommandRepo | None = None,
        clock_margin_ms: int = 2000,
        on_request: Callable[[], None] | None = None,
        retention_ms: int | None = DEFAULT_HISTORY_RETENTION_MS,
    ) -> None:
        if clock_margin_ms < 0:
            raise ValueError("negative clock margin")
        if retention_ms is not None and (type(retention_ms) is not int or retention_ms <= 0):
            raise ValueError("history retention must be a positive integer or None")
        self._on_request, self._history, self._episodes = on_request, history, episodes
        self._projection = projection or HistoryProjection(history, episodes, events, commands)
        self._margin, self._retention_ms = clock_margin_ms, retention_ms
        self._locks: dict[tuple[str, str, str], asyncio.Lock] = {}

    def _is_stale_flat_boundary(
        self, latest: hm.ProjectionBoundary, cov: Span, now_ms: int
    ) -> bool:
        return (
            self._retention_ms is not None
            and latest.mode == "settled"
            and bool(latest.seeds)
            and all(s.quantity == 0 for _, s in latest.seeds)
            and cov.start > latest.cutoff_ms + 1
            and (now_ms - latest.cutoff_ms) > self._retention_ms
        )

    async def rebaseline_stale_flat_boundary(
        self, scope: HistoryScope, symbol: str, *, now_ms: int
    ) -> bool:
        """Reset an unrecoverable post-retention flat boundary without deleting episodes."""
        async with self._lock_for(scope, symbol):
            latest = await self._episodes.load_boundary(scope, symbol)
            cov = await self._history.complete_frontier_span(scope, symbol)
            if not latest or not cov or not self._is_stale_flat_boundary(latest, cov, now_ms):
                return False
            removed = await self._episodes.clear_boundaries(scope, symbol)
            if removed > 0:
                log.info(
                    "history capture re-baselined stale flat boundary account_id=%s symbol=%s",
                    scope.account_id,
                    symbol,
                )
            return removed > 0

    def set_on_request(self, on_request: Callable[[], None] | None) -> None:
        self._on_request = on_request

    def _lock_for(self, scope: HistoryScope, symbol: str) -> asyncio.Lock:
        key = (scope.account_id, scope.environment, symbol)
        if key not in self._locks:
            self._locks[key] = asyncio.Lock()
        return self._locks[key]

    async def _initial_seeds(
        self, scope: HistoryScope, symbol: str, win: Window | Span, after: PositionBoundary
    ) -> dict[PosSide, hm.PositionSeed]:
        fills = await self._history.fills(scope, symbol, win)
        seeds = infer_starting_seeds(
            after, win, fills, placeholder_ref=lambda leg: f"seed:{win.start}:{leg.value}"
        )
        for leg, s in seeds.items():
            if s.public_ref is not None:
                ref = await self._episodes.reserve_ref(scope, symbol, leg, s.public_ref)
                seeds[leg] = replace(s, public_ref=ref)
        return seeds

    async def publish_reconciled(
        self,
        scope: HistoryScope,
        symbol: str,
        window: Window | Span,
        *,
        before: PositionBoundary,
        after: PositionBoundary,
        cutoff: int,
        order_sources: Mapping[int, hm.TradeSource] | None = None,
        recorded_at: int | None = None,
        notify_eligible: bool = False,
        delta: hm.ImportDelta | None = None,
    ) -> tuple[StoredEpisode, ...]:
        """Prove unchanged boundaries, seed once, and atomically publish the replayed projection."""
        if not symbol:
            raise ValueError("capture symbol required")
        if before.symbol != symbol or after.symbol != symbol:
            raise HistoryReconciliationError("boundary symbol mismatch")
        async with self._lock_for(scope, symbol):
            before.prove_unchanged(after, cutoff, clock_margin_ms=self._margin)
            latest = await self._episodes.load_boundary(scope, symbol)
            seeds = (
                await self._initial_seeds(scope, symbol, window, after)
                if latest is None
                else latest.seed_map()
            )
            stored = await self._projection.publish_window(
                scope,
                symbol,
                window,
                seeds=seeds,
                ending=after.quantities(),
                order_sources=order_sources,
                recorded_at=recorded_at,
                notify_eligible=notify_eligible,
                delta=delta,
            )
            msg = "history capture published account_id=%s symbol=%s episodes=%d"
            log.info(msg, scope.account_id, symbol, len(stored))
            return stored

    async def capture_and_publish(
        self,
        scope: HistoryScope,
        symbol: str,
        window: Window | Span,
        *,
        snapshots: PositionSnapshotClient,
        synchronizer: HistorySynchronizer,
        order_sources: Mapping[int, hm.TradeSource] | None = None,
        request_budget: int = 8,
        clock_ms: Callable[[], int] | None = None,
        notify_eligible: bool = False,
        sleep: Callable[[float], Awaitable[None]] | None = None,
    ) -> tuple[tuple[StoredEpisode, ...], Span]:
        """Import to the live edge and publish the bracketed cutoff."""
        if not symbol:
            raise ValueError("capture symbol required")

        async def _snap() -> PositionBoundary:
            b = await read_boundary(snapshots, scope, symbol, clock_ms=clock_ms)
            if self._on_request is not None:
                self._on_request()
            return b

        before = await _snap()
        edge = max(window.end, before.response_received)
        rebaselined = await self.rebaseline_stale_flat_boundary(scope, symbol, now_ms=edge)
        origin = await self._episodes.load_boundary(scope, symbol, kind="origin")
        if rebaselined:
            cov = await self._history.complete_frontier_span(scope, symbol)
            if cov and window.start < cov.start:
                window = Span(cov.start, max(window.end, cov.start))
        import_start = origin.cutoff_ms if origin is not None else window.start
        delta = await synchronizer.sync_fills(
            scope, symbol, Span(import_start, edge), request_budget=request_budget
        )
        after = await _snap()
        fspan = await self._history.complete_frontier_span(scope, symbol)
        frontier = fspan.end if fspan is not None else None
        if frontier is None or frontier < window.start:
            raise HistoryReconciliationError("capture window has no complete coverage")
        cutoff = min(frontier, after.request_started - self._margin)
        if cutoff < before.response_received and frontier >= before.response_received:
            delay_s = (before.response_received + self._margin - after.request_started) / 1000.0
            if delay_s > 0:
                await (sleep or asyncio.sleep)(delay_s)
            after = await _snap()
            cutoff = min(frontier, after.request_started - self._margin)
        if cutoff < window.start:
            raise HistoryReconciliationError("capture window has no provable coverage")
        replay = await self._projection.plan_replay(scope, symbol, delta, window.start)
        if replay.start_ms > cutoff:
            listed = tuple(await self._episodes.list_range(scope, symbol, window.start, cutoff))
            return listed, Span(cutoff, cutoff)
        pub = Span(replay.start_ms, cutoff)
        fresh = pub.end >= after.response_received - hm.LIVE_ELIGIBLE_MS
        stored = await self.publish_reconciled(
            scope,
            symbol,
            pub,
            before=before,
            after=after,
            cutoff=cutoff,
            order_sources=order_sources,
            recorded_at=after.response_received,
            notify_eligible=notify_eligible and fresh,
            delta=delta,
        )
        out = stored or tuple(await self._episodes.list_range(scope, symbol, window.start, pub.end))
        return out, pub

    async def prepare_window(self, scope: HistoryScope, symbol: str, now_ms: int) -> Span | None:
        """Compute the next due import span from durable state without exchange reads."""
        if not symbol:
            raise ValueError("capture symbol required")
        if type(now_ms) is not int or now_ms < 0:
            raise ValueError("capture clock must be a nonnegative integer")
        cov = await self._history.complete_frontier_span(scope, symbol)
        if cov is None or cov.end + self._margin > now_ms:
            return None
        cap_end = (await self._history.capture_state(scope, symbol) or {}).get("cap_end_ms")
        _, dirty_from = await self._history.projection_state(scope, symbol)
        if dirty_from is None and cap_end is not None and cov.end <= cap_end:
            return None
        origin = await self._episodes.load_boundary(scope, symbol, kind="origin")
        latest = await self._episodes.load_boundary(scope, symbol)
        stale = latest is not None and self._is_stale_flat_boundary(latest, cov, now_ms)
        return Span(cov.start if origin is None or stale else origin.cutoff_ms, cov.end)

    async def run_scheduled(
        self,
        scope: HistoryScope,
        symbol: str,
        *,
        snapshots: PositionSnapshotClient,
        synchronizer: HistorySynchronizer,
        now_ms: int,
        request_budget: int = 1,
        order_sources: Mapping[int, hm.TradeSource] | None = None,
        clock_ms: Callable[[], int] | None = None,
    ) -> bool:
        """Publish one due window; returns False without exchange I/O when nothing is due."""
        win = await self.prepare_window(scope, symbol, now_ms)
        if win is None:
            return False
        try:
            _, pub = await self.capture_and_publish(
                scope,
                symbol,
                win,
                snapshots=snapshots,
                synchronizer=synchronizer,
                request_budget=request_budget,
                order_sources=order_sources,
                clock_ms=clock_ms,
                notify_eligible=True,
            )
        except Exception as exc:
            prev = (await self._history.capture_state(scope, symbol) or {}).get("cap_end_ms")
            err = safe_fragment(type(exc).__name__, "error", limit=64)
            await self._history.record_capture(
                scope, symbol, start_ms=win.start, end_ms=prev, now_ms=now_ms, error=err
            )
            raise
        await self._history.record_capture(
            scope, symbol, start_ms=pub.start, end_ms=pub.end, now_ms=now_ms
        )
        return True
