"""Application boot sequence, mainnet preflight, position-mode bootstrap, and teardown."""

from __future__ import annotations

import asyncio
import uuid
from collections.abc import Callable
from typing import Any

from copytradeaster import logging_utils as _lu
from copytradeaster.aster.user_stream import UserStream
from copytradeaster.notifications.models import NotificationSeverity
from copytradeaster.trading import follower_lifecycle as _fl
from copytradeaster.trading import master_boundary as _mb
from copytradeaster.trading.executor import resolve_boot_unknowns

log = _lu.get_logger(__name__)
_TASKS = (
    "_bridge_watchdog_task",
    "_sweep_task",
    "_ingest_task",
    "_heartbeat_task",
    "_stream_task",
    "_leverage_task",
    "_master_recovery_task",
)


async def _emit(
    app: Any, ek: str, kind: str, text: str, sev=NotificationSeverity.WARN, aid: str | None = None
) -> None:
    kw = {"account_id": aid} if aid is not None else {}
    await app._emit_notification(event_key=ek, kind=kind, severity=sev, text=text, **kw)


async def mainnet_preflight(app: Any, now_ms_fn: Callable[[], int]) -> None:
    from copytradeaster.onboarding.models import DirectOnboardingConfig
    from copytradeaster.onboarding.preflight import run_mainnet_preflight

    c = app.cfg
    acfg = DirectOnboardingConfig.from_profile(
        c.network_profile,
        expected_egress_ips=tuple(c.aster_egress_ips),
        require_agent_ip_whitelist=c.require_agent_ip_whitelist,
        expected_position_mode=c.position_mode,
    )
    base = dict(
        profile=c.network_profile,
        settings=c,
        commands=app.commands,
        agent_config=acfg,
        builder_max_fee_rate=c.max_fee_rate,
        now_ms=now_ms_fn,
    )
    account_ids = (
        list(app._real_follower_ids())
        if app._is_signal_bridge_mode()
        else ["main", *app._real_follower_ids()]
    )
    for aid in account_ids:
        ident = app.credentials.identity(aid)
        row = await app.db.fetchone("SELECT * FROM accounts WHERE id=?", (aid,))
        bdr = c.builder_address if row and row["identity_source"] == "builder" else ""
        rep = await run_mainnet_preflight(
            **base,
            reads=app._client_for(aid),
            account_id=aid,
            expected_signer_address=ident.signer,
            user_address=ident.user,
            builder_address=bdr,
        )
        if rep.blocked:
            raise RuntimeError(f"mainnet preflight {aid}: {','.join(rep.blocked_names())}")
    _fl.check_mainnet_file_hygiene(c)


async def _ensure_mode(app: Any, client: Any, aid: str, want_hedge: bool, is_master: bool) -> None:
    is_mainnet = app.cfg.network_profile.is_mainnet
    try:
        if await client.get_position_mode(aid) != want_hedge:
            if is_mainnet:
                role = "master" if is_master else "follower"
                raise RuntimeError(f"mainnet {role} mode changed after preflight")
            log.warning("position mode mismatch on %s - fixing", aid)
            await client.set_position_mode(aid, want_hedge)
    except Exception as exc:
        if is_mainnet:
            m = f"mainnet follower mode unverified: {aid}"
            if is_master:
                m = "mainnet master position mode unreadable"
            raise RuntimeError(m) from exc
        cat = _lu.error_category(exc)
        log.warning("position mode unavailable for %s (%s)", aid, cat)
        tail = (
            "master; торговые команды с несовместимым режимом будут отклонены биржей"
            if is_master
            else "follower; требуется проверка"
        )
        text = f"Не удалось проверить режим позиции {tail} (категория: {cat})."
        ek = f"warning:position-mode:{_lu.safe_fragment(aid)}:{app._notification_token}:{cat}"
        await _emit(app, ek, "engine.position_mode", text, aid=aid)


async def bootstrap_position_modes(app: Any, *, boot_concurrency: int) -> None:
    want = app.cfg.position_mode == "HEDGE"
    if not app._is_signal_bridge_mode():
        await _ensure_mode(app, app.master_client, "main", want, is_master=True)
    if not (real := [fr for fr in app.followers if fr.execution_mode != "SHADOW"]):
        return
    sem = asyncio.Semaphore(min(boot_concurrency, len(real)))

    async def _one(fr) -> None:
        async with sem:
            await _ensure_mode(app, fr.client, fr.account_id, want, is_master=False)

    await asyncio.gather(*(_one(fr) for fr in real))


async def wait_for_stream_startup(app: Any, *, timeout_s: float) -> bool:
    try:
        await asyncio.wait_for(app._stream_ready.wait(), timeout=timeout_s)
        return True
    except TimeoutError:
        log.warning("master user stream unavailable; starting with authoritative REST polling")
        text = (
            "Поток master временно недоступен; разрешена только уменьшающая "
            "риск REST-сверка до post-connect snapshot."
        )
        ek = f"warning:master-stream:{app._notification_token}:rest-fallback"
        await _emit(app, ek, "engine.stream_fallback", text, aid="main")
        return False


async def _heartbeat_loop(app: Any, now_ms_fn: Callable[[], int]) -> None:
    interval = min(max(app.cfg.reconcile_interval_s / 2, 1.0), 10.0)
    while not app.stop_event.is_set():
        try:
            await asyncio.wait_for(app.stop_event.wait(), timeout=interval)
            return
        except TimeoutError:
            if not await app.settings.heartbeat(app._runtime_id, now_ms_fn()):
                log.error("runtime lease changed; stopping stale process")
                app.stop_event.set()
                return


async def start_app(
    app: Any, clock_drift_max_ms: int, resnapshot_every: int, now_ms_fn: Callable[[], int]
) -> None:
    cfg = app.cfg
    _fl.disable_core_dumps()
    app._entry_admission_ready = app._stream_connected = app._ready = False
    app._stream_epoch = 0
    app._stream_ready.clear()
    lp, mb = getattr(cfg, "log_path", _lu.DEFAULT_LOG_PATH), getattr(cfg, "log_max_bytes", 10485760)
    _lu.setup_logging(
        cfg.log_level, log_path=lp, max_bytes=mb, backup_count=getattr(cfg, "log_backup_count", 5)
    )
    if app.db.conn is None:
        await app.db.connect()
    await app.db.migrate()
    app._runtime_id = uuid.uuid4().hex
    await app.settings.start_runtime(app._runtime_id, now_ms_fn())
    app._heartbeat_task = asyncio.create_task(_heartbeat_loop(app, now_ms_fn))
    accounts = await app.db.fetchall("SELECT * FROM accounts ORDER BY id")
    _fl.validate_shadow_boot(cfg, accounts)
    await app.credentials.load()
    fls = [
        app.runtime_for_row(r) for r in accounts if r["role"] == "follower" and int(r["enabled"])
    ]
    await app.follower_registry.load_at_boot(fls)
    if (drift := abs(await app.master_client.server_time() - now_ms_fn())) > clock_drift_max_ms:
        raise RuntimeError(f"clock drift {drift}ms exceeds {clock_drift_max_ms}ms")
    resolved = await resolve_boot_unknowns(
        app._client_for, app.commands, app.links, order_observer=app._observe_history_order
    )
    if (infl := await app.commands.in_flight()) or resolved.unresolved:
        await app.settings.set_flag("ready", "false")
        await app.settings.set_flag("degraded", f"boot-unresolved:{len(infl)}")
        ek = f"degraded:boot-unresolved:{app._notification_token}:{len(infl)}"
        msg = "Запуск остановлен: неразрешённые команды требуют восстановления."
        await _emit(app, ek, "engine.degraded", msg)
        raise RuntimeError(f"boot recovery required: {len(infl)} in-flight command(s) unresolved")
    if cfg.network_profile.is_mainnet:
        await mainnet_preflight(app, now_ms_fn)
    await app._bootstrap_position_modes()
    app._filters_cache = (await app.master_client.exchange_info(force=True)).tradable_filters()
    if app._is_signal_bridge_mode():
        try:
            await app.leverage.refresh_catalog()
        except Exception as exc:
            log.warning("initial leverage catalog refresh failed: %s", _lu.error_category(exc))
        app._leverage_task = asyncio.create_task(app.leverage.run(app.stop_event))
        await _mb.set_master_not_ready(app, "bridge-awaiting-initial-state")
        if app.bridge_server is None:
            raise RuntimeError("Signal Bridge server was not initialized")
        await app.bridge_server.start()
        app._bridge_watchdog_task = asyncio.create_task(app._bridge_watchdog_loop())
        app._sweep_task = asyncio.create_task(_mb.periodic_sweep(app, resnapshot_every))
        log.info(
            "signal bridge boot complete (close-only until first master-state; url=%s)",
            app.bridge_server.base_url,
        )
        return
    await app.projector.rebuild_full(app.master_client, "main")
    _mb.sync_shadow_marks(app)
    try:
        await app.leverage.refresh_catalog()
    except Exception as exc:
        log.warning("initial leverage catalog refresh failed: %s", _lu.error_category(exc))
    ek = f"app:{app._notification_token}:startup-reconciliation"
    await _emit(
        app, ek, "engine.startup", "Запущена стартовая сверка позиций.", NotificationSeverity.INFO
    )
    rep = await app.reconciler.reconcile(app.projector.state, reason="startup")
    await app._record_sweep_failures(rep)
    app._leverage_task = asyncio.create_task(app.leverage.run(app.stop_event))

    async def _on_ev(ev) -> None:
        app._enqueue(ev.raw, received_at=ev.received_at)

    async def _on_reconn() -> None:
        app._stream_reconnect_count += 1
        log.info("master stream transport reconnected - awaiting authoritative boundary")
        await _mb.set_master_not_ready(app, "stream-reconnecting")

    async def _on_disc() -> None:
        app._stream_epoch = getattr(app, "_stream_epoch", 0) + 1
        app._stream_connected = False
        app.projector.mark_dirty("*")
        await _mb.set_master_not_ready(app, "stream-disconnected")

    app.stream = UserStream(
        client=app.master_client,
        account_id="main",
        ws_base=cfg.ws_user_base,
        keepalive_min=cfg.listenkey_keepalive_min,
        on_event=_on_ev,
        on_reconnect=_on_reconn,
        on_connected=app._on_stream_connected,
        on_disconnected=_on_disc,
    )
    app._ingest_task = asyncio.create_task(_mb.ingest_loop(app))
    app._stream_task = asyncio.create_task(app.stream.run(app.stop_event))
    stream_ready = await app._wait_for_stream_startup()
    app._sweep_task = asyncio.create_task(_mb.periodic_sweep(app, resnapshot_every))
    if not stream_ready:
        await _mb.set_master_not_ready(app, "stream-startup-timeout")


async def _step(label: str, coro, timeout_s: float) -> None:
    try:
        await asyncio.wait_for(coro, timeout=timeout_s)
    except Exception as exc:
        log.warning("stop step %s failed: %s", label, _lu.error_category(exc))


async def stop_app_impl(app: Any, step_timeout_s: float) -> None:
    if getattr(app, "_stop_complete", False):
        return
    try:
        app._ready = app._entry_admission_ready = app._stream_connected = False
        if (se := getattr(app, "stop_event", None)) is not None:
            se.set()
        t = step_timeout_s
        if (bs := getattr(app, "bridge_server", None)) is not None:
            await _step("bridge-server-stop", bs.stop(), t)
        if (disp := getattr(app, "_delta_dispatcher", None)) is not None:
            await _step("drain-master-deltas", disp.drain_and_fence(close=True, timeout_s=t), t)
        if (coord := getattr(app, "coordinator", None)) is not None:
            await _step("close-generation-admission", coord.close_generation_admission(), t)
            await _step("close-postfill-admission", coord.close_postfill_admission(), t)
        tasks = [tk for n in _TASKS if (tk := getattr(app, n, None)) is not None]
        for n in _TASKS:
            if getattr(app, n, None) is not None:
                setattr(app, n, None)
        for tk in tasks:
            tk.cancel()
        if tasks:
            await _step("join-tasks", asyncio.gather(*tasks, return_exceptions=True), t)
        if (s := getattr(app, "settings", None)) is not None:
            await _step("ready-false", s.set_flag("ready", "false"), t)
        if coord is not None:
            await _step("drain-postfill", coord.drain_postfill_tasks(), t + 5.0)
        ck = getattr(getattr(app, "master_client", None), "close_listen_key", None)
        if getattr(app, "stream", None) and callable(ck):
            await _step("close-listen-key", ck("main"), t)
        if (http := getattr(app, "http", None)) is not None:
            await _step("http-close", http.aclose(), t)
        if (db := getattr(app, "db", None)) is not None:
            await _step("db-close", db.close(), t)
    finally:
        app._stop_complete = True


async def observe_history_order(
    app: Any, account_id: str, command_key: str, kind: str, order: Any
) -> None:
    from copytradeaster.storage.history import HistoryScope

    fr = app.follower_registry.get(account_id)
    if app.cfg.dry_run or account_id == "main" or fr is None:
        return
    env = "shadow" if fr.execution_mode == "SHADOW" else app.cfg.network_profile.name.lower()
    await app.history.observe_order(
        HistoryScope(account_id, env),
        order,
        kind=kind,
        command_key=command_key,
        observed_at=order.update_time,
    )
    if (hook := app.history_mark_dirty) is not None:
        try:
            hook(account_id, env, order.symbol)
        except Exception:
            log.warning("history dirty hint failed account_id=%s", account_id)


async def handle_command_confirmed(
    app: Any, account_id: str, action: Any, command_key: str | None = None
) -> None:
    from copytradeaster.notifications.formatter import format_confirmed_action

    sa = _lu.safe_fragment(account_id)
    if command_key is not None:
        ek = f"command:{_lu.safe_fragment(command_key, 'unknown')}"
    else:
        sk = _lu.safe_fragment(getattr(action.kind, "value", action.kind))
        ek = f"command:unknown:{sa}:{sk}:{_lu.safe_fragment(getattr(action, 'symbol', 'symbol'))}"
    txt = format_confirmed_action(action, account_id=account_id)
    await app._emit_notification(
        event_key=ek,
        kind="execution.confirmed",
        severity=NotificationSeverity.INFO,
        account_id=account_id,
        text=txt,
    )
    try:
        await app.coordinator.on_command_confirmed(account_id, action)
    except Exception:
        log.exception("post-fill admission failed (account_id=%s key=%s)", sa, ek)
