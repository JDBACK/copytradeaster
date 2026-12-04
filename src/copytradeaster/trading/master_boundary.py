"""Master stream ingest and generation-fenced boundary recovery."""

from __future__ import annotations

import asyncio
import contextlib
from collections.abc import Callable
from typing import Any

from copytradeaster.logging_utils import error_category, get_logger, safe_fragment
from copytradeaster.master.projector import symbols_for_raw
from copytradeaster.notifications.models import NotificationSeverity
from copytradeaster.trading import delta_dispatcher as _dd
from copytradeaster.trading import sweep as _sw

log = get_logger(__name__)
_h = _sw._h
DeltaDispatcher, MasterIngestEnvelope = _dd.DeltaDispatcher, _dd.MasterIngestEnvelope
periodic_sweep, record_sweep_failures = _sw.periodic_sweep, _sw.record_sweep_failures
sweep_hold_reason, sync_shadow_marks = _sw.sweep_hold_reason, _sw.sync_shadow_marks
UNSETTLED_DRAIN_TIMEOUT_S = 10.0


async def _emit(app: Any, ek: str, kind: str, sev: NotificationSeverity, text: str) -> None:
    await app._emit_notification(event_key=ek, kind=kind, severity=sev, text=text)


def release_pending_generation(pending: dict[int, int], generation: Any) -> None:
    if generation is None:
        return
    with contextlib.suppress(TypeError, ValueError):
        key = int(generation)
        if (left := pending.get(key, 0) - 1) <= 0:
            pending.pop(key, None)
        else:
            pending[key] = left


async def consume_envelope(
    app: Any, env: MasterIngestEnvelope, now_fn: Callable[[], float], max_age_s: float
) -> None:
    age = max(now_fn() - env.received_at, 0.0)
    if (m := getattr(app, "metrics", None)) is not None:
        m.observe_ingest_age(age)
    if age > max_age_s:
        _h(app, "_mark_master_dirty", mark_master_dirty)(env.raw, "ingest-backlog-stale")
        return
    await app.projector.apply_raw(env.raw, generation=env.generation)


def enqueue_master_event(
    app: Any, raw: dict, received_at: float | None, now_fn: Callable[[], float]
) -> None:
    q, pend = app._ingest_queue, getattr(app, "_pending_generations", None)
    app._master_event_seq = getattr(app, "_master_event_seq", 0) + 1
    if q.full():
        dropped = None
        with contextlib.suppress(asyncio.QueueEmpty):
            dropped = q.get_nowait()
            q.task_done()
        app._ingest_dropped += 1
        if dropped is not None:
            if pend is not None:
                release_pending_generation(pend, getattr(dropped, "generation", None))
            _h(app, "_mark_master_dirty", mark_master_dirty)(dropped.raw, "ingest-overflow")
    gen = app.projector.generation
    q.put_nowait(MasterIngestEnvelope(raw, gen, now_fn() if received_at is None else received_at))
    if pend is not None:
        pend[gen] = pend.get(gen, 0) + 1
    if (m := getattr(app, "metrics", None)) is not None:
        m.set_ingest(q.qsize(), len(pend or ()), app._ingest_dropped)
    if getattr(app, "_master_boundary_active", False):
        _h(app, "_mark_master_dirty", mark_master_dirty)(raw, "event-during-master-boundary")


def _request_recovery(app: Any, syms: tuple[str, ...], reason: str, *, force: bool) -> None:
    app.projector.mark_dirty(*syms)
    app._entry_admission_ready = app._ready = False
    if (sr := getattr(app, "_stream_ready", None)) is not None:
        sr.clear()
    if (req := getattr(app, "_master_recovery_requested", None)) is None:
        req = app._master_recovery_requested = asyncio.Event()
    cur = str(getattr(app, "_master_recovery_reason", "") or "")
    keep = req.is_set() and cur.startswith("critical:") and not reason.startswith("critical:")
    if force or not keep:
        app._master_recovery_reason = reason
    req.set()
    if not getattr(app, "_master_boundary_active", False):
        _h(app, "_ensure_master_recovery_task", ensure_master_recovery_task)()


def mark_master_dirty(app: Any, raw: dict, reason: str) -> None:
    _request_recovery(app, tuple(symbols_for_raw(raw)), reason, force=False)


async def on_master_critical(app: Any, reason: str) -> None:
    """Fail closed immediately and schedule critical recovery off ingest_loop."""
    crit = reason if reason.startswith("critical:") else f"critical:{reason}"
    _request_recovery(app, ("*",), crit, force=True)


def ensure_master_recovery_task(app: Any) -> None:
    if (se := getattr(app, "stop_event", None)) is not None and se.is_set():
        return
    if (t := getattr(app, "_master_recovery_task", None)) is None or t.done():
        fn = _h(app, "_master_recovery_loop", master_recovery_loop)
        app._master_recovery_task = asyncio.create_task(fn())


async def master_recovery_loop(app: Any) -> None:
    while app._master_recovery_requested.is_set() and not app.stop_event.is_set():
        app._master_recovery_requested.clear()
        reason = str(getattr(app, "_master_recovery_reason", "master-dirty") or "master-dirty")
        try:
            await app._establish_master_boundary(reason)
        except Exception as exc:
            cat, set_nr = (
                error_category(exc),
                _h(app, "_set_master_not_ready", set_master_not_ready),
            )
            if not reason.startswith("critical:"):
                log.error("dirty master recovery failed (%s): %s", reason, cat)
                await set_nr(f"master-recovery:{reason}:{cat}")
                return
            sr = safe_fragment(reason.removeprefix("critical:"))
            log.error("critical master resnapshot failed (%s): %s", sr, cat)
            await set_nr(f"critical-resnapshot:{sr}:{cat}")
            ek = f"critical:master-resnapshot:{app._notification_token}:{sr}:{cat}"
            msg = (
                f"Критическое восстановление master не выполнено (событие: {sr}, категория: {cat})."
            )
            await _emit(app, ek, "engine.critical_recovery", NotificationSeverity.CRITICAL, msg)
            return


async def set_master_not_ready(app: Any, reason: str) -> None:
    app._entry_admission_ready = app._ready = False
    app._stream_ready.clear()
    await app.settings.set_flag("ready", "false")
    await app.settings.set_flag("degraded", reason)


def _drifted(app: Any, epoch: int, seq: int) -> bool:
    return (
        not app._stream_connected
        or getattr(app, "_stream_epoch", 0) != epoch
        or getattr(app, "_master_event_seq", 0) != seq
        or bool(app.projector.dirty_symbols)
    )


async def publish_master_ready(
    app: Any, was_ready: bool, stream_epoch: int, event_seq: int
) -> bool:
    await app.settings.set_flag("ready", "true")
    if _drifted(app, stream_epoch, event_seq):
        await _h(app, "_set_master_not_ready", set_master_not_ready)("master-changed-before-ready")
        return False
    app._entry_admission_ready = app._ready = True
    app._stream_ready.set()
    if not was_ready:
        ek = f"app:{app._notification_token}:ready"
        await _emit(app, ek, "engine.ready", NotificationSeverity.INFO, "Движок готов к работе.")
    log.info("READY master_generation=%d", app.projector.generation)
    return True


async def _has_unsettled(app: Any, aids: set[str]) -> bool:
    async def _def(a: Any, ids: set[str]) -> list:
        return (
            [r for r in await a.commands.in_flight() if str(r["account_id"]) in ids] if ids else []
        )

    get_u = _h(app, "_unsettled_for", _def)
    if not (unsettled := await get_u(aids)):
        return False
    ex = getattr(app, "executor", None) or getattr(
        getattr(app, "coordinator", None), "_executor", None
    )
    if not callable(wait_idle := getattr(ex, "wait_until_idle", None)):
        return True
    active = sorted({str(r["account_id"]) for r in unsettled if r["account_id"] is not None})
    locks = getattr(ex, "_locks", None)
    busy = (
        [a for a in active if (lk := locks.get(a)) and lk.locked()]
        if isinstance(locks, dict)
        else active
    )
    if not busy:
        return True
    with contextlib.suppress(TimeoutError):
        tasks = [wait_idle(a) for a in busy]
        await asyncio.wait_for(
            asyncio.gather(*tasks, return_exceptions=True), UNSETTLED_DRAIN_TIMEOUT_S
        )
    return bool(await get_u(aids))


async def establish_master_boundary(app: Any, reason: str, max_passes: int) -> bool:
    """Rebuild master and validate followers before admitting new exposure."""
    if (lock := getattr(app, "_master_boundary_lock", None)) is None:
        lock = app._master_boundary_lock = asyncio.Lock()
    set_nr = _h(app, "_set_master_not_ready", set_master_not_ready)

    async def _rebuild(disp: Any) -> None:
        await app.projector.rebuild_full(app.master_client, "main")
        if disp is not None:
            disp.fence_generation(app.projector.generation)
        _sw.sync_shadow_marks(app)

    async def _sweep(tag: str, *, admit: bool = False):
        if admit:
            app._entry_admission_ready = True
        try:
            rep = await app.reconciler.reconcile(app.projector.state, reason=tag)
        finally:
            if admit:
                app._entry_admission_ready = False
        await app._record_sweep_failures(rep)
        per, fails = getattr(rep, "per_account", None) or {}, getattr(rep, "failures", None) or {}
        if await _has_unsettled(app, {a for a, n in per.items() if n >= 0 and a not in fails}):
            phase = "entry" if admit else "close-only"
            raise RuntimeError(f"{phase} follower reconciliation incomplete")
        return rep

    async with lock:
        was_ready, app._master_boundary_active = app._ready, True
        try:
            await set_nr(reason)
            epoch, disp = getattr(app, "_stream_epoch", 0), getattr(app, "_delta_dispatcher", None)
            pub_sys = _h(app, "_publish_system_state_change", _sw.publish_system_state_change)
            for attempt in range(1, max_passes + 1):
                if (req := getattr(app, "_master_recovery_requested", None)) is not None:
                    req.clear()
                await app.drain_master_deltas()
                seq = getattr(app, "_master_event_seq", 0)
                await _rebuild(disp)
                await _sweep("post-stream-close-only")
                if not app._stream_connected or getattr(app, "_stream_epoch", 0) != epoch:
                    return False
                if getattr(app, "_master_event_seq", 0) != seq or app.projector.dirty_symbols:
                    log.info(
                        "master boundary pass %d/%d not quiescent; retrying", attempt, max_passes
                    )
                    app.projector.mark_dirty("*")
                    continue
                await _rebuild(disp)
                if not _drifted(app, epoch, seq):
                    entry = await _sweep("post-stream-entry", admit=True)
                    if not _drifted(app, epoch, seq):
                        pub_fn = _h(app, "_publish_master_ready", publish_master_ready)
                        pub = await pub_fn(was_ready=was_ready, stream_epoch=epoch, event_seq=seq)
                        if pub and await app._sweep_hold_reason(entry) is None:
                            await app.settings.clear_degraded()
                            pub_sys()
                        return pub
                app.projector.mark_dirty("*")
            app.projector.mark_dirty("*")
            await set_nr("master-boundary-not-quiescent")
            return False
        finally:
            app._master_boundary_active = False
            req = getattr(app, "_master_recovery_requested", None)
            if req is not None and req.is_set():
                _h(app, "_ensure_master_recovery_task", ensure_master_recovery_task)()


async def ingest_loop(app: Any) -> None:
    while not app.stop_event.is_set():
        env = await app._ingest_queue.get()
        if (pend := getattr(app, "_pending_generations", None)) is not None:
            release_pending_generation(pend, getattr(env, "generation", None))
        try:
            await app._consume(env)
        except Exception as exc:
            log.error("ingest processing failed: %s", error_category(exc))
        finally:
            app._ingest_queue.task_done()


async def on_delta(app: Any, delta: Any) -> None:
    if callable(maybe_ref := getattr(app, "_maybe_refresh_filters_for_symbols", None)):
        syms = {pos.key.symbol for pos in delta.state.positions.values()}
        syms.update(s for s in getattr(delta, "changed_symbols", ()) if s and s != "*")
        if syms:
            await maybe_ref(syms)
    if callable(is_br := getattr(app, "_is_signal_bridge_mode", None)) and is_br():
        if (shadow := getattr(app, "shadow_exchange", None)) is not None:
            for pos in delta.state.positions.values():
                if pos.mark_price > 0:
                    shadow.set_market_price(pos.mark_price)
        await app.coordinator.on_master_delta(delta)
        return
    try:
        await app.projector.refresh_mark_prices(
            app.master_client, "main", delta.changed_symbols, target_state=delta.state
        )
    except Exception as exc:
        cat = error_category(exc)
        log.error("master mark refresh failed: %s", cat)
        await app.settings.set_flag("degraded", f"master-mark-refresh:{cat}")
        stamp = safe_fragment(getattr(delta.state, "event_time", 0), "snapshot")
        cs = getattr(delta, "changed_symbols", ())
        syms = "-".join(sorted(safe_fragment(s) for s in cs)) or "all"
        ek = f"degraded:master-mark-refresh:{app._notification_token}:{stamp}:{syms}:{cat}"
        msg = f"Не удалось обновить mark price master (категория: {cat})."
        await _emit(app, ek, "engine.degraded", NotificationSeverity.WARN, msg)
        return
    for pos in delta.state.positions.values():
        app.shadow_exchange.set_market_price(pos.mark_price)
    await app.coordinator.on_master_delta(delta)
