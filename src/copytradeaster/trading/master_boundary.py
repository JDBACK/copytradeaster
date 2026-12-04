"""Master stream ingest, generation-fenced delta dispatch, and boundary recovery.

Extracted from ``app.py`` so the composition root stays focused on boot,
dependency wiring, and teardown while all stream-boundary, dirty-recovery,
and periodic-sweep invariants live in one dedicated trading module.
"""

from __future__ import annotations

import asyncio
import contextlib
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from typing import Any

from copytradeaster.domain.models import PositionKey, PosSide
from copytradeaster.logging_utils import error_category, get_logger, safe_fragment
from copytradeaster.master.projector import MasterDelta, MasterState, symbols_for_raw
from copytradeaster.notifications.models import NotificationSeverity
from copytradeaster.trading.reconciler import build_snapshot_scope
from copytradeaster.trading.snapshots import ACCOUNT_RESOURCES

log = get_logger(__name__)


@dataclass(frozen=True, slots=True)
class MasterIngestEnvelope:
    raw: dict
    generation: int
    received_at: float


class DeltaDispatcher:
    """Async generation-fenced coalescing dispatcher for master WS deltas.

    Keeps ``ingest_loop`` draining WS frames in milliseconds while followers
    fan out under bounded concurrency, coalescing pending symbols within one
    generation and dropping stale generations across boundaries/pauses/stop.
    """

    def __init__(self, handler: Callable[[MasterDelta], Awaitable[None]]) -> None:
        self._handler = handler
        self._min_generation = 0
        self._pending: tuple[int, set[str], MasterState] | None = None
        self._worker: asyncio.Task[None] | None = None
        self._closed = False

    def enqueue(self, delta: MasterDelta) -> None:
        if self._closed:
            return
        generation = int(getattr(delta.state, "generation", 0))
        if generation < self._min_generation:
            return
        if self._pending is not None:
            pending_gen, pending_symbols, pending_state = self._pending
            if generation < pending_gen:
                return
            if generation == pending_gen:
                pending_symbols.update(delta.changed_symbols)
                merged_state = delta.state
                if delta.state.is_scrolled and delta.state.visible_keys is not None:
                    extra_closed: set[PositionKey] = set()
                    inferred_open_episodes = delta.state.open_episode_keys
                    if pending_state.is_scrolled and pending_state.visible_keys is not None:
                        extra_closed.update(
                            k
                            for k in pending_state.visible_keys
                            if k not in delta.state.positions and k not in delta.state.visible_keys
                        )
                    elif not pending_state.is_scrolled:
                        if "*" in pending_symbols and inferred_open_episodes is None:
                            inferred_open_episodes = frozenset(pending_state.positions) | frozenset(
                                delta.state.positions
                            )
                        for sym in pending_symbols:
                            if not sym or sym == "*":
                                continue
                            for side in (PosSide.LONG, PosSide.SHORT, PosSide.BOTH):
                                candidate = PositionKey(symbol=sym, pos_side=side)
                                if (
                                    candidate not in pending_state.positions
                                    and candidate not in delta.state.positions
                                    and candidate not in delta.state.visible_keys
                                ):
                                    extra_closed.add(candidate)
                    if extra_closed or inferred_open_episodes != delta.state.open_episode_keys:
                        merged_state = delta.state.snapshot_copy()
                        if extra_closed:
                            merged_state.visible_keys = delta.state.visible_keys | frozenset(
                                extra_closed
                            )
                        if inferred_open_episodes != delta.state.open_episode_keys:
                            merged_state.open_episode_keys = inferred_open_episodes
                self._pending = (generation, pending_symbols, merged_state)
            else:
                self._pending = (generation, set(delta.changed_symbols), delta.state)
        else:
            self._pending = (generation, set(delta.changed_symbols), delta.state)
        if self._worker is None or self._worker.done():
            self._worker = asyncio.create_task(self._run())

    def fence_generation(self, min_generation: int) -> None:
        self._min_generation = max(self._min_generation, int(min_generation))
        if self._pending is not None and self._pending[0] < self._min_generation:
            self._pending = None

    async def drain_and_fence(
        self,
        *,
        min_generation: int | None = None,
        timeout_s: float = 10.0,
        close: bool = False,
    ) -> None:
        if close:
            self._closed = True
        if min_generation is not None:
            self._min_generation = max(self._min_generation, int(min_generation))
        self._pending = None
        worker = self._worker
        if worker is None or worker.done():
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
                self._worker = asyncio.create_task(self._run())
                worker = self._worker
            remaining = deadline - loop.time()
            if remaining <= 0:
                raise TimeoutError("timed out waiting for master delta dispatcher")
            await asyncio.wait_for(asyncio.shield(worker), timeout=remaining)

    async def _run(self) -> None:
        while self._pending is not None and not self._closed:
            generation, symbols, state = self._pending
            self._pending = None
            if generation < self._min_generation:
                continue
            try:
                await self._handler(MasterDelta(changed_symbols=frozenset(symbols), state=state))
            except asyncio.CancelledError:
                raise
            except Exception as exc:  # noqa: BLE001 - isolate background dispatch errors
                log.error("master delta dispatch failed: %s", error_category(exc))


def release_pending_generation(pending: dict[int, int], generation: Any) -> None:
    """Decrement one queued envelope's generation count (overflow/consume)."""
    if generation is None:
        return
    try:
        key = int(generation)
    except (TypeError, ValueError):
        return
    left = pending.get(key, 0) - 1
    if left <= 0:
        pending.pop(key, None)
    else:
        pending[key] = left


async def consume_envelope(
    app: Any,
    envelope: MasterIngestEnvelope,
    *,
    now_monotonic: Callable[[], float],
    max_age_s: float,
) -> None:
    age_s = max(now_monotonic() - envelope.received_at, 0.0)
    metrics = getattr(app, "metrics", None)
    if metrics is not None:
        metrics.observe_ingest_age(age_s)
    if age_s > max_age_s:
        app._mark_master_dirty(envelope.raw, "ingest-backlog-stale")
        return
    await app.projector.apply_raw(envelope.raw, generation=envelope.generation)


def enqueue_master_event(
    app: Any,
    raw: dict,
    *,
    received_at: float | None,
    now_monotonic: Callable[[], float],
) -> None:
    """Queue one frame with the current authoritative generation."""
    q = app._ingest_queue
    app._master_event_seq = getattr(app, "_master_event_seq", 0) + 1
    if q.full():
        dropped: MasterIngestEnvelope | None = None
        with contextlib.suppress(asyncio.QueueEmpty):
            dropped = q.get_nowait()
            q.task_done()
        app._ingest_dropped += 1
        if dropped is not None:
            pending_overflow = getattr(app, "_pending_generations", None)
            if pending_overflow is not None:
                release_pending_generation(pending_overflow, getattr(dropped, "generation", None))
            app._mark_master_dirty(dropped.raw, "ingest-overflow")
    generation = app.projector.generation
    q.put_nowait(
        MasterIngestEnvelope(
            raw=raw,
            generation=generation,
            received_at=now_monotonic() if received_at is None else received_at,
        )
    )
    pending = getattr(app, "_pending_generations", None)
    if pending is not None:
        pending[generation] = pending.get(generation, 0) + 1
    metrics = getattr(app, "metrics", None)
    if metrics is not None:
        metrics.set_ingest(
            q.qsize(),
            len(pending) if pending is not None else 0,
            getattr(app, "_ingest_dropped", 0),
        )
    if getattr(app, "_master_boundary_active", False):
        app._mark_master_dirty(raw, "event-during-master-boundary")


def mark_master_dirty(app: Any, raw: dict, reason: str) -> None:
    app.projector.mark_dirty(*symbols_for_raw(raw))
    app._entry_admission_ready = False
    app._ready = False
    app._stream_ready.clear()
    existing_reason = str(getattr(app, "_master_recovery_reason", "") or "")
    if not (
        app._master_recovery_requested.is_set()
        and existing_reason.startswith("critical:")
        and not reason.startswith("critical:")
    ):
        app._master_recovery_reason = reason
    app._master_recovery_requested.set()
    if getattr(app, "_master_boundary_active", False):
        return
    app._ensure_master_recovery_task()


def ensure_master_recovery_task(app: Any) -> None:
    stop_event = getattr(app, "stop_event", None)
    if stop_event is not None and stop_event.is_set():
        return
    task = getattr(app, "_master_recovery_task", None)
    if task is None or task.done():
        app._master_recovery_task = asyncio.create_task(app._master_recovery_loop())


async def master_recovery_loop(app: Any) -> None:
    while app._master_recovery_requested.is_set() and not app.stop_event.is_set():
        app._master_recovery_requested.clear()
        reason = str(getattr(app, "_master_recovery_reason", "master-dirty") or "master-dirty")
        try:
            await app._establish_master_boundary(reason)
        except Exception as exc:  # noqa: BLE001 - periodic/reconnect retries
            category = error_category(exc)
            if reason.startswith("critical:"):
                raw_reason = reason.removeprefix("critical:")
                safe_reason = safe_fragment(raw_reason)
                log.error("critical master resnapshot failed (%s): %s", raw_reason, category)
                await app._set_master_not_ready(f"critical-resnapshot:{safe_reason}:{category}")
                await app._emit_notification(
                    event_key=(
                        f"critical:master-resnapshot:{app._notification_token}:"
                        f"{safe_reason}:{category}"
                    ),
                    kind="engine.critical_recovery",
                    severity=NotificationSeverity.CRITICAL,
                    text=(
                        "Критическое восстановление master не выполнено "
                        f"(событие: {safe_reason}, категория: {category})."
                    ),
                )
            else:
                log.error("dirty master recovery failed (%s): %s", reason, category)
                await app._set_master_not_ready(f"master-recovery:{reason}:{category}")
            return


async def set_master_not_ready(app: Any, reason: str) -> None:
    app._entry_admission_ready = False
    app._ready = False
    app._stream_ready.clear()
    await app.settings.set_flag("ready", "false")
    await app.settings.set_flag("degraded", reason)


def publish_system_state_change(app: Any) -> None:
    """Revalidate AccountState-backed DTOs without another Aster read."""
    snapshots = getattr(app, "follower_snapshots", None)
    registry = getattr(app, "follower_registry", None)
    if snapshots is None or registry is None:
        return
    for runtime in registry.snapshot():
        if runtime.execution_mode != "REAL":
            continue
        snapshots.republish(
            runtime.account_id,
            resources=ACCOUNT_RESOURCES,
            source="system-state",
        )


async def publish_master_ready(
    app: Any,
    *,
    was_ready: bool,
    stream_epoch: int,
    event_seq: int,
) -> bool:
    """Publish READY only if the proven boundary is still current."""
    await app.settings.set_flag("ready", "true")
    if (
        not app._stream_connected
        or getattr(app, "_stream_epoch", 0) != stream_epoch
        or getattr(app, "_master_event_seq", 0) != event_seq
        or app.projector.dirty_symbols
    ):
        await app._set_master_not_ready("master-changed-before-ready")
        return False
    app._entry_admission_ready = True
    app._ready = True
    app._stream_ready.set()
    if not was_ready:
        await app._emit_notification(
            event_key=f"app:{app._notification_token}:ready",
            kind="engine.ready",
            severity=NotificationSeverity.INFO,
            text="Движок готов к работе.",
        )
    log.info("READY master_generation=%d", app.projector.generation)
    return True


def reachable_followers(report: Any) -> set[str]:
    """Accounts whose sweep read+recompute succeeded (no -1, no failure)."""
    per_account = getattr(report, "per_account", None) or {}
    failures = getattr(report, "failures", None) or {}
    return {aid for aid, n in per_account.items() if n >= 0 and aid not in failures}


UNSETTLED_DRAIN_TIMEOUT_S = 10.0


async def unsettled_for(app: Any, account_ids: set[str]) -> list:
    if not account_ids:
        return []
    return [row for row in await app.commands.in_flight() if str(row["account_id"]) in account_ids]


async def _has_unsettled(app: Any, account_ids: set[str]) -> bool:
    """Return True if any reachable account still has an unsettled command.

    If a concurrent in-process mutation (e.g. a post-fill recompute or
    overlapping delta fan-out) currently holds the executor lock for an
    unsettled account, wait up to ``UNSETTLED_DRAIN_TIMEOUT_S`` for that
    active mutation to finish before re-checking. Orphaned/unresolved rows
    (no active lock, or still unsettled after draining) fail closed.
    """
    unsettled = await app._unsettled_for(account_ids)
    if not unsettled:
        return False
    executor = getattr(app, "executor", None) or getattr(
        getattr(app, "coordinator", None), "_executor", None
    )
    wait_until_idle = getattr(executor, "wait_until_idle", None)
    if not callable(wait_until_idle):
        return True
    active_ids = sorted(
        {str(row["account_id"]) for row in unsettled if row["account_id"] is not None}
    )
    if not active_ids:
        return True
    locks = getattr(executor, "_locks", None)
    if isinstance(locks, dict):
        busy_ids = [aid for aid in active_ids if (lk := locks.get(aid)) is not None and lk.locked()]
    else:
        busy_ids = active_ids
    if not busy_ids:
        return True
    with contextlib.suppress(TimeoutError):
        await asyncio.wait_for(
            asyncio.gather(*(wait_until_idle(aid) for aid in busy_ids), return_exceptions=True),
            timeout=UNSETTLED_DRAIN_TIMEOUT_S,
        )
    return bool(await app._unsettled_for(account_ids))


async def establish_master_boundary(app: Any, reason: str, *, max_passes: int) -> bool:
    """Rebuild master and validate followers before admitting increases."""
    lock = getattr(app, "_master_boundary_lock", None)
    if lock is None:
        lock = asyncio.Lock()
        app._master_boundary_lock = lock
    async with lock:
        was_ready = app._ready
        app._master_boundary_active = True
        try:
            await app._set_master_not_ready(reason)
            stream_epoch = getattr(app, "_stream_epoch", 0)
            for attempt in range(1, max_passes + 1):
                recovery_requested = getattr(app, "_master_recovery_requested", None)
                if recovery_requested is not None:
                    recovery_requested.clear()
                await app.drain_master_deltas()
                event_seq = getattr(app, "_master_event_seq", 0)
                await app.projector.rebuild_full(app.master_client, "main")
                dispatcher = getattr(app, "_delta_dispatcher", None)
                if dispatcher is not None:
                    dispatcher.fence_generation(app.projector.generation)
                app._sync_shadow_marks()

                close_only = await app.reconciler.reconcile(
                    app.projector.state, reason="post-stream-close-only"
                )
                await app._record_sweep_failures(close_only)
                reachable = reachable_followers(close_only)
                faulted = set(getattr(close_only, "per_account", None) or {}) - reachable
                if faulted:
                    log.info(
                        "boundary tolerating faulted followers: %s",
                        ",".join(sorted(safe_fragment(a) for a in faulted)),
                    )
                if await _has_unsettled(app, reachable):
                    raise RuntimeError("close-only follower reconciliation incomplete")
                if not app._stream_connected or getattr(app, "_stream_epoch", 0) != stream_epoch:
                    return False
                if getattr(app, "_master_event_seq", 0) != event_seq or app.projector.dirty_symbols:
                    log.info(
                        "master boundary pass %d/%d was not quiescent; retrying",
                        attempt,
                        max_passes,
                    )
                    app.projector.mark_dirty("*")
                    continue

                await app.projector.rebuild_full(app.master_client, "main")
                if dispatcher is not None:
                    dispatcher.fence_generation(app.projector.generation)
                app._sync_shadow_marks()
                if (
                    not app._stream_connected
                    or getattr(app, "_stream_epoch", 0) != stream_epoch
                    or getattr(app, "_master_event_seq", 0) != event_seq
                    or app.projector.dirty_symbols
                ):
                    app.projector.mark_dirty("*")
                    continue

                app._entry_admission_ready = True
                entry = await app.reconciler.reconcile(
                    app.projector.state, reason="post-stream-entry"
                )
                app._entry_admission_ready = False
                await app._record_sweep_failures(entry)
                if await _has_unsettled(app, reachable_followers(entry)):
                    raise RuntimeError("entry follower reconciliation incomplete")
                if (
                    not app._stream_connected
                    or getattr(app, "_stream_epoch", 0) != stream_epoch
                    or getattr(app, "_master_event_seq", 0) != event_seq
                    or app.projector.dirty_symbols
                ):
                    app.projector.mark_dirty("*")
                    continue
                published = await app._publish_master_ready(
                    was_ready=was_ready,
                    stream_epoch=stream_epoch,
                    event_seq=event_seq,
                )
                if published and await app._sweep_hold_reason(entry) is None:
                    await app.settings.clear_degraded()
                    app._publish_system_state_change()
                return published

            app.projector.mark_dirty("*")
            await app._set_master_not_ready("master-boundary-not-quiescent")
            return False
        finally:
            app._master_boundary_active = False
            recovery_requested = getattr(app, "_master_recovery_requested", None)
            if recovery_requested is not None and recovery_requested.is_set():
                app._ensure_master_recovery_task()


async def ingest_loop(app: Any) -> None:
    while not app.stop_event.is_set():
        envelope = await app._ingest_queue.get()
        pending = getattr(app, "_pending_generations", None)
        if pending is not None:
            release_pending_generation(pending, getattr(envelope, "generation", None))
        try:
            await app._consume(envelope)
        except Exception as exc:  # noqa: BLE001 - one bad event must not kill ingest
            log.error("ingest processing failed: %s", error_category(exc))
        finally:
            app._ingest_queue.task_done()


async def on_delta(app: Any, delta: Any) -> None:
    maybe_refresh = getattr(app, "_maybe_refresh_filters_for_symbols", None)
    if callable(maybe_refresh):
        delta_symbols = {pos.key.symbol for pos in delta.state.positions.values()}
        delta_symbols.update(s for s in getattr(delta, "changed_symbols", ()) if s and s != "*")
        if delta_symbols:
            await maybe_refresh(delta_symbols)
    is_bridge = getattr(app, "_is_signal_bridge_mode", None)
    if callable(is_bridge) and is_bridge():
        shadow = getattr(app, "shadow_exchange", None)
        if shadow is not None:
            for position in delta.state.positions.values():
                if position.mark_price > 0:
                    shadow.set_market_price(position.mark_price)
        await app.coordinator.on_master_delta(delta)
        return
    try:
        await app.projector.refresh_mark_prices(
            app.master_client,
            "main",
            delta.changed_symbols,
            target_state=delta.state,
        )
    except Exception as exc:  # noqa: BLE001 - safety gate around REST refresh
        category = error_category(exc)
        log.error("master mark refresh failed: %s", category)
        await app.settings.set_flag("degraded", f"master-mark-refresh:{category}")
        delta_stamp = safe_fragment(getattr(delta.state, "event_time", 0), "snapshot")
        symbols = (
            "-".join(
                sorted(safe_fragment(symbol) for symbol in getattr(delta, "changed_symbols", ()))
            )
            or "all"
        )
        await app._emit_notification(
            event_key=(
                f"degraded:master-mark-refresh:{app._notification_token}:"
                f"{delta_stamp}:{symbols}:{category}"
            ),
            kind="engine.degraded",
            severity=NotificationSeverity.WARN,
            text=f"Не удалось обновить mark price master (категория: {category}).",
        )
        return
    for position in delta.state.positions.values():
        app.shadow_exchange.set_market_price(position.mark_price)
    await app.coordinator.on_master_delta(delta)


async def on_master_critical(app: Any, reason: str) -> None:
    """Fail closed immediately and schedule critical recovery off ingest_loop."""
    app.projector.mark_dirty("*")
    app._entry_admission_ready = False
    app._ready = False
    stream_ready = getattr(app, "_stream_ready", None)
    if stream_ready is not None:
        stream_ready.clear()
    critical_reason = reason if reason.startswith("critical:") else f"critical:{reason}"
    app._master_recovery_reason = critical_reason
    recovery_requested = getattr(app, "_master_recovery_requested", None)
    if recovery_requested is None:
        recovery_requested = asyncio.Event()
        app._master_recovery_requested = recovery_requested
    recovery_requested.set()
    if getattr(app, "_master_boundary_active", False):
        return
    app._ensure_master_recovery_task()


async def sweep_snapshot_scope(app: Any) -> set[str] | None:
    try:
        open_rows = await app.trades.all_open()
    except Exception as exc:  # noqa: BLE001 - fail closed to authoritative
        log.warning("sweep scope unreadable (%s); using all-symbol snapshot", error_category(exc))
        return None
    master_state_fn = getattr(app, "_master_state", None)
    master_state = master_state_fn() if callable(master_state_fn) else app.projector.state
    master_symbols = [str(key.symbol) for key in master_state.positions]
    episode_symbols = [str(row["symbol"]) for row in open_rows]
    snapshots = getattr(app, "follower_snapshots", None)
    active_fn = getattr(snapshots, "active_symbols", None)
    follower_symbols = active_fn() if callable(active_fn) else ()
    scope = build_snapshot_scope(
        whitelist=app.cfg.symbol_whitelist,
        master_symbols=master_symbols,
        episode_symbols=episode_symbols,
        follower_symbols=follower_symbols,
    )
    return scope or None


async def record_sweep_failures(app: Any, report: Any) -> list[str]:
    failures = getattr(report, "failures", None) or {}
    if not failures:
        per_account = getattr(report, "per_account", None) or {}
        failures = {aid: "error" for aid, n in per_account.items() if n < 0}
    recorded: list[str] = []
    for account_id in sorted(failures):
        reason = (
            f"follower:{safe_fragment(account_id)}"
            f":sweep-failed:{safe_fragment(failures[account_id])}"
        )
        await app.settings.set_flag("degraded", reason)
        recorded.append(reason)
    return recorded


async def sweep_hold_reason(app: Any, report: Any) -> str | None:
    """Authoritative convergence proof required before clearing degraded."""
    try:
        failures = getattr(report, "failures", None) or {}
        if not failures:
            per_account = getattr(report, "per_account", None) or {}
            failures = {aid: "error" for aid, n in per_account.items() if n < 0}
        if failures:
            shown = ",".join(
                f"{safe_fragment(a)}:{safe_fragment(c)}" for a, c in sorted(failures.items())[:5]
            )
            return f"sweep-failed:{shown}"
        if not app._ready:
            return "not-ready"
        if not getattr(report, "authoritative", False):
            return "scoped-snapshot"
        diverged = {
            aid: n for aid, n in (getattr(report, "per_account", None) or {}).items() if n != 0
        }
        if diverged:
            shown = ",".join(f"{safe_fragment(a)}={n}" for a, n in sorted(diverged.items())[:5])
            return f"unconverged:{shown}"
        evaluated = set(getattr(report, "per_account", None) or {})
        if {fr.account_id for fr in app.followers} - evaluated:
            return "incomplete-follower-report"
        is_bridge = getattr(app, "_is_signal_bridge_mode", None)
        if callable(is_bridge) and is_bridge():
            bridge_source = getattr(app, "bridge_source", None)
            if bridge_source is None or not bridge_source.has_initial_state:
                return "bridge-awaiting-initial-state"
            if not bridge_source.is_fresh():
                return "bridge-stale"
        elif app.projector.dirty_symbols:
            shown = ",".join(sorted(safe_fragment(s) for s in app.projector.dirty_symbols)[:5])
            return f"master-dirty:{shown}"
        in_flight = await app.commands.in_flight()
        if in_flight:
            statuses = ",".join(sorted({str(row["status"]) for row in in_flight}))
            return f"in-flight:{statuses}:{len(in_flight)}"
        if len(app._real_follower_ids()) > app.cfg.max_followers:
            return "real-follower-cap-exceeded"
        if any(
            not app.leverage.is_ready(aid, symbol)
            for aid in app._real_follower_ids()
            for symbol in app.cfg.symbol_whitelist
            if symbol and symbol != "*"
        ):
            return "leverage-not-ready"
        pending = app.leverage.pending_count()
        if pending:
            return f"leverage-pending:{pending}"
        return None
    except Exception as exc:  # noqa: BLE001 - a broken gate holds degraded, never clears
        return f"gate-error:{error_category(exc)}"


async def periodic_sweep(app: Any, *, default_resnapshot_every: int) -> None:
    sweep_count = 0
    while not app.stop_event.is_set():
        try:
            await asyncio.wait_for(app.stop_event.wait(), timeout=app.cfg.reconcile_interval_s)
            return
        except TimeoutError:
            pass
        try:
            sweep_count += 1
            resnapshot_every = max(
                1,
                int(
                    getattr(
                        getattr(app, "cfg", None),
                        "master_resnapshot_every_sweeps",
                        default_resnapshot_every,
                    )
                ),
            )
            is_bridge = getattr(app, "_is_signal_bridge_mode", None)
            if callable(is_bridge) and is_bridge():
                check_bridge = getattr(app, "_check_bridge_health", None)
                if callable(check_bridge):
                    await check_bridge()
                bridge_source = getattr(app, "bridge_source", None)
                if bridge_source is None or not bridge_source.has_initial_state:
                    continue
                if sweep_count % resnapshot_every == 0:
                    refresh_filters = getattr(app, "_refresh_filters_cache", None)
                    if callable(refresh_filters):
                        await refresh_filters()
                app._sync_shadow_marks()
                scope = (
                    None
                    if sweep_count % resnapshot_every == 0
                    else await app._sweep_snapshot_scope()
                )
                report = await app.reconciler.reconcile(
                    bridge_source.state.snapshot_copy(), reason="sweep", snapshot_scope=scope
                )
                await app._record_sweep_failures(report)
                hold_reason = await app._sweep_hold_reason(report)
                if hold_reason is None:
                    await app.settings.clear_degraded()
                    app._publish_system_state_change()
                else:
                    log.info("sweep holds degraded (%s)", hold_reason)
                continue
            if (
                not app._stream_connected
                or app.projector.dirty_symbols
                or sweep_count % resnapshot_every == 0
            ):
                if sweep_count % resnapshot_every == 0:
                    refresh_filters = getattr(app, "_refresh_filters_cache", None)
                    if callable(refresh_filters):
                        await refresh_filters()
                await app._establish_master_boundary("periodic-snapshot")
                continue
            app._sync_shadow_marks()
            scope = await app._sweep_snapshot_scope()
            report = await app.reconciler.reconcile(
                app.projector.state, reason="sweep", snapshot_scope=scope
            )
            await app._record_sweep_failures(report)
            hold_reason = await app._sweep_hold_reason(report)
            if hold_reason is None:
                await app.settings.clear_degraded()
                app._publish_system_state_change()
            else:
                log.info("sweep holds degraded (%s)", hold_reason)
        except Exception as exc:  # noqa: BLE001
            log.error("periodic sweep failed: %s", error_category(exc))


__all__ = [
    "DeltaDispatcher",
    "MasterIngestEnvelope",
    "consume_envelope",
    "enqueue_master_event",
    "ensure_master_recovery_task",
    "establish_master_boundary",
    "ingest_loop",
    "mark_master_dirty",
    "master_recovery_loop",
    "on_delta",
    "on_master_critical",
    "periodic_sweep",
    "publish_master_ready",
    "publish_system_state_change",
    "reachable_followers",
    "record_sweep_failures",
    "release_pending_generation",
    "set_master_not_ready",
    "sweep_hold_reason",
    "sweep_snapshot_scope",
    "unsettled_for",
]
