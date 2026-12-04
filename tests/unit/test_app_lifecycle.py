"""WP4 application lifecycle and REAL/SHADOW routing boundaries."""

import asyncio
from contextlib import asynccontextmanager, suppress
from decimal import Decimal
from types import SimpleNamespace

import pytest

import copytradeaster.app as app_module
from copytradeaster.app import (
    MASTER_INGEST_MAX_AGE_S,
    TESTNET_REST_URL,
    TESTNET_WS_URL,
    App,
    MasterIngestEnvelope,
    validate_shadow_boot,
)
from copytradeaster.aster.models import OrderDTO
from copytradeaster.aster.shadow import ShadowExchange
from copytradeaster.domain.models import AccountState
from copytradeaster.notifications.models import NotificationEvent, NotificationSeverity
from copytradeaster.trading.coordinator import FollowerRuntime
from copytradeaster.trading.leverage import LeverageManager
from copytradeaster.trading.master_boundary import (
    ensure_master_recovery_task,
    ingest_loop,
    master_recovery_loop,
    on_master_critical,
)
from copytradeaster.trading.reconciler import ReconcileReport
from copytradeaster.trading.registry import FollowerRegistry
from copytradeaster.trading.snapshots import FollowerSnapshotStore
from tests.conftest import make_settings
from tests.support.factories import make_open_action
from tests.unit.aster.test_trading_api import ORDER_RESPONSE


def cfg(*, shadow_enabled: bool, rest: str = TESTNET_REST_URL, ws: str = TESTNET_WS_URL):
    return SimpleNamespace(
        shadow_accounts_enabled=shadow_enabled, rest_base_url=rest, ws_user_base=ws
    )


def account(
    aid: str, *, role: str = "follower", enabled: int = 1, execution_mode: str = "REAL"
) -> dict:
    return {"id": aid, "role": role, "enabled": enabled, "execution_mode": execution_mode}


def _app(tmp_path, name: str = "app", notifier=None) -> App:
    return App(make_settings(tmp_path, name=name, encryption_key="ab" * 32), notifier)


async def _ret(val=None):
    return val


class _StubProjector:
    state = object()

    def __init__(self) -> None:
        self.generation, self.dirty_symbols = 0, frozenset()

    def mark_dirty(self, *symbols: str) -> None:
        self.dirty_symbols = frozenset(symbols or ("*",))

    async def rebuild_full(self, _client, account_id: str) -> None:
        assert account_id == "main"
        self.generation += 1
        self.dirty_symbols = frozenset()


def _boundary_app(*, ready: bool = False, settings=None, reconciler=None, executor=None) -> App:
    app = App.__new__(App)
    app.master_client, app.projector = object(), _StubProjector()
    app.reconciler, app.executor, app.settings = reconciler, executor, settings
    app._stream_connected, app._stream_epoch, app._master_event_seq = True, 1, 0
    app._entry_admission_ready, app._ready = ready, ready
    app._stream_ready = asyncio.Event()
    if ready:
        app._stream_ready.set()
    app._master_boundary_active = False
    app._master_boundary_lock = asyncio.Lock()
    app._master_recovery_requested = asyncio.Event()
    app._notification_token = "boundary-test"
    return app


def test_disabled_shadow_row_does_not_block_restart():
    validate_shadow_boot(
        cfg(shadow_enabled=False, rest="https://lookalike.invalid", ws="wss://main.invalid/ws"),
        [account("main", role="master"), account("shadow-old", enabled=0, execution_mode="SHADOW")],
    )


def test_enabled_shadow_requires_exact_official_testnet_urls():
    rows = [account("main", role="master"), account("shadow-1", execution_mode="SHADOW")]
    validate_shadow_boot(cfg(shadow_enabled=True), rows)
    for bad in (
        cfg(shadow_enabled=True, rest="https://fapi.asterdex-testnet.com.evil.example"),
        cfg(shadow_enabled=True, ws="wss://fstream.asterdex.com/ws"),
    ):
        with pytest.raises(RuntimeError, match="official Aster testnet"):
            validate_shadow_boot(bad, rows)


def test_runtime_factory_keeps_shadow_off_real_client():
    app, real_client = App.__new__(App), object()
    app.cfg, app.shadow_exchange = cfg(shadow_enabled=True), ShadowExchange(hedge=False)
    app._make_client = lambda: real_client
    shadow, real = (
        app.runtime_for_row(account("shadow-1", execution_mode="SHADOW")),
        app.runtime_for_row(account("copyc1")),
    )
    assert shadow.client is app.shadow_exchange and shadow.execution_mode == "SHADOW"
    assert real.client is real_client and real.execution_mode == "REAL"


async def test_stop_is_concurrent_safe_and_closes_resources_once(tmp_path):
    app, calls = _app(tmp_path), {"http": 0, "db": 0}

    async def inc(key: str):
        calls[key] += 1

    app.http.aclose = lambda: inc("http")
    app.db.close = lambda: inc("db")
    app._ready = True
    await asyncio.gather(app.stop(), app.stop(), app.stop())
    await app.stop()
    assert calls == {"http": 1, "db": 1} and not app._ready and app.stop_event.is_set()
    tasks = ("_sweep_task", "_ingest_task", "_heartbeat_task", "_stream_task", "_leverage_task")
    assert all(getattr(app, t) is None for t in tasks)


async def test_stop_stops_live_leverage_worker_before_closing_resources(tmp_path):
    app, order = _app(tmp_path), []

    async def worker():
        try:
            await app.stop_event.wait()
        finally:
            order.append("leverage-stopped")

    async def mark(tag: str):
        order.append(tag)

    app._leverage_task = asyncio.create_task(worker())
    app.http.aclose = lambda: mark("http-closed")
    app.db.close = lambda: mark("db-closed")
    app._ready = True
    await app.stop()
    assert app._leverage_task is None and "leverage-stopped" in order
    assert order.index("leverage-stopped") < order.index("db-closed")


async def test_reopen_paused_admission_never_enables_durable_entry_gate(tmp_path):
    app, observed = _app(tmp_path, "pause"), []
    await app.db.connect()
    await app.db.migrate()

    async def open_adm():
        observed.append(await app.settings.get_flag("allow_new_entries"))

    app.coordinator.open_generation_admission = open_adm
    await app.settings.set_flag("allow_new_entries", "false")
    await app.reopen_entries_while_paused()
    assert observed == ["false"]
    assert await app.settings.get_flag("allow_new_entries") == "false"
    await app.settings.set_flag("allow_new_entries", "true")
    with pytest.raises(RuntimeError, match="entries are enabled"):
        await app.reopen_entries_while_paused()
    assert observed == ["false"]
    await app.stop()


def _lifecycle_test_app():
    class _FlatCoord:
        def __init__(self):
            self.snapshot_calls, self.invalidated = 0, False

        async def snapshot_follower_locked(self, rt):
            if self.invalidated:
                raise AssertionError("credential cache was invalidated; no second snapshot allowed")
            self.snapshot_calls += 1
            return AccountState(rt.account_id, Decimal(0), {}, [])

    @asynccontextmanager
    async def _mctx(_aid):
        yield

    app = App.__new__(App)
    app.follower_registry = FollowerRegistry([FollowerRuntime("copyc1", object(), identity=None)])
    app.coordinator = _FlatCoord()
    app.commands = SimpleNamespace(in_flight=lambda: _ret([]))
    app.executor = SimpleNamespace(mutation_context=_mctx)
    return app


async def test_unpublish_after_commit_does_not_resnapshot_after_cache_invalidation():
    app = _lifecycle_test_app()
    async with app.follower_lifecycle("copyc1") as lc:
        await lc.assert_safe_to_remove()
        app.coordinator.invalidated = True
        removed = await lc.unpublish_after_commit()
    assert removed.account_id == "copyc1" and app.coordinator.snapshot_calls == 1
    assert app.follower_registry.get("copyc1") is None


async def test_unpublish_after_commit_requires_recorded_precondition():
    app = _lifecycle_test_app()
    async with app.follower_lifecycle("copyc1") as lc:
        with pytest.raises(RuntimeError, match="successful assert_safe_to_remove"):
            await lc.unpublish_after_commit()
    assert app.follower_registry.get("copyc1") is not None


async def test_app_accepts_structured_notifier_callback_and_emits_explicit_event(tmp_path):
    events: list[NotificationEvent] = []
    app = _app(tmp_path, "notify", lambda e: _ret(events.append(e)))
    await app._emit_notification(
        event_key="app:test:ready",
        kind="engine.ready",
        severity=NotificationSeverity.INFO,
        text="plain ready",
        account_id="copyc1",
    )
    await app.stop()
    e = events[0]
    assert (e.event_key, e.account_id, e.kind, e.severity, e.text) == (
        "app:test:ready",
        "copyc1",
        "engine.ready",
        NotificationSeverity.INFO,
        "plain ready",
    )


async def test_app_confirmation_isolated_notifier_failure_still_starts_postfill():
    confirmed = []

    async def broken(_e):
        raise RuntimeError("outbox unavailable")

    app = App.__new__(App)
    app.notifier = SimpleNamespace(emit=broken)
    app.coordinator = SimpleNamespace(
        on_command_confirmed=lambda a, x: _ret(confirmed.append((a, x)))
    )
    action = make_open_action(payload={"symbol": "BTCUSDT"}, client_order_id="ct-test")
    await app._on_confirmed("copyc1", action, "abc123")
    assert confirmed == [("copyc1", action)]


def test_app_composes_leverage_control_plane(tmp_path):
    app = _app(tmp_path, "lev")
    assert isinstance(app.leverage, LeverageManager)
    assert app.coordinator._leverage is app.leverage
    expected = tuple(dict.fromkeys(s.strip().upper() for s in app.cfg.symbol_whitelist))
    assert app.leverage._symbols == expected


def test_master_entry_admission_requires_ready_connected_and_clean_projection():
    app = App.__new__(App)
    app._entry_admission_ready, app._stream_connected = True, True
    app.cfg, app.follower_registry = SimpleNamespace(max_followers=10), FollowerRegistry()
    app.projector = SimpleNamespace(dirty_symbols=frozenset())
    assert app._master_entry_admitted() is True
    app.projector.dirty_symbols = frozenset({"BTCUSDT"})
    assert app._master_entry_admitted() is False
    app.projector.dirty_symbols, app._stream_connected = frozenset(), False
    assert app._master_entry_admitted() is False
    app._stream_connected, app._entry_admission_ready = True, False
    assert app._master_entry_admitted() is False


async def test_successful_master_boundary_republishes_system_state_after_degraded_clears():
    seq: list[tuple] = []
    settings = SimpleNamespace(
        set_flag=lambda k, v: _ret(seq.append(("flag", k, v))),
        clear_degraded=lambda: _ret(seq.append(("clear-degraded",))),
    )
    reconciler = SimpleNamespace(
        reconcile=lambda _s, reason="": _ret(
            ReconcileReport(per_account={"copyc1": 0}, authoritative=True)
        )
    )
    app = _boundary_app(ready=True, settings=settings, reconciler=reconciler)
    app.follower_registry = FollowerRegistry([FollowerRuntime("copyc1", object(), identity=None)])
    app.follower_snapshots = FollowerSnapshotStore()
    app.follower_snapshots.publish(AccountState("copyc1", Decimal("1000"), {}, []))
    orig = app.follower_snapshots.get("copyc1")
    assert orig is not None
    app.follower_snapshots.subscribe(
        lambda p: seq.append(("snapshot", p.source, p.resources, p.captured_at))
    )
    app._record_sweep_failures = lambda _r: _ret([])
    app._unsettled_for = lambda _a: _ret([])
    app._sweep_hold_reason = lambda _r: _ret(None)
    assert await app._establish_master_boundary("periodic-snapshot") is True
    idx = seq.index(("clear-degraded",))
    expected_res = frozenset({"dashboard", "positions", "status"})
    assert [i for i in seq[idx + 1 :] if i[0] == "snapshot"] == [
        ("snapshot", "system-state", expected_res, orig.captured_at)
    ]


async def test_stream_startup_timeout_selects_real_rest_fallback(monkeypatch):
    app, events = App.__new__(App), []
    app._stream_ready, app._notification_token = asyncio.Event(), "test-token"
    app._emit_notification = lambda **kw: _ret(events.append(NotificationEvent(**kw)))
    monkeypatch.setattr(app_module, "STREAM_READY_TIMEOUT_S", 0.001)
    assert await app._wait_for_stream_startup() is False
    assert events[0].kind == "engine.stream_fallback" and events[0].account_id == "main"


def test_ingest_overflow_marks_dropped_symbol_dirty_and_requests_recovery():
    app, marked = App.__new__(App), []
    app.projector = SimpleNamespace(generation=7)
    app._ingest_queue, app._ingest_dropped = asyncio.Queue(maxsize=1), 0
    app._mark_master_dirty = lambda raw, reason: marked.append((raw, reason))
    first = {"e": "ORDER_TRADE_UPDATE", "E": 1, "o": {"s": "BTCUSDT", "x": "TRADE"}}
    second = {"e": "ORDER_TRADE_UPDATE", "E": 2, "o": {"s": "ETHUSDT", "x": "TRADE"}}
    app._enqueue(first)
    app._enqueue(second)
    queued = app._ingest_queue.get_nowait()
    assert app._ingest_dropped == 1 and marked == [(first, "ingest-overflow")]
    assert queued.raw == second and queued.generation == 7


async def test_ingest_backlog_age_matches_master_freshness_boundary(monkeypatch):
    app, applied, marked = App.__new__(App), [], []
    app.projector = SimpleNamespace(
        apply_raw=lambda raw, *, generation: _ret(applied.append((raw, generation)))
    )
    app._mark_master_dirty = lambda raw, reason: marked.append((raw, reason))
    monkeypatch.setattr(app_module.time, "monotonic", lambda: 100.0)
    at_b, over_b = {"e": "ACCOUNT_UPDATE", "E": 1}, {"e": "ACCOUNT_UPDATE", "E": 2}
    await app._consume(MasterIngestEnvelope(at_b, 3, 100.0 - MASTER_INGEST_MAX_AGE_S))
    await app._consume(MasterIngestEnvelope(over_b, 3, 100.0 - MASTER_INGEST_MAX_AGE_S - 0.001))
    assert applied == [(at_b, 3)] and marked == [(over_b, "ingest-backlog-stale")]


def _observe_app(*, network_name: str = "TESTNET"):
    app, observed = App.__new__(App), {}
    app.cfg = SimpleNamespace(dry_run=False, network_profile=SimpleNamespace(name=network_name))
    app.follower_registry = SimpleNamespace(get=lambda _aid: SimpleNamespace(execution_mode="REAL"))
    app.history = SimpleNamespace(
        observe_order=lambda sc, _o, **kw: _ret(observed.__setitem__("scope", sc))
    )
    app.history_mark_dirty = None
    order = OrderDTO.model_validate({**ORDER_RESPONSE, "symbol": "BTCUSDT"})
    return (
        app,
        order,
        {"account_id": "copy1", "command_key": "cmd-1", "kind": "MARKET_OPEN"},
        observed,
    )


async def test_observe_history_order_marks_symbol_dirty():
    app, order, params, obs = _observe_app()
    hints = []
    app.history_mark_dirty = lambda a, e, s: hints.append((a, e, s))
    await app._observe_history_order(order=order, **params)
    assert obs["scope"].account_id == "copy1" and hints == [("copy1", "testnet", "BTCUSDT")]


async def test_observe_history_order_survives_broken_hint():
    app, order, params, obs = _observe_app()
    app.history_mark_dirty = lambda _a, _e, _s: (_ for _ in ()).throw(
        RuntimeError("hint sink down")
    )
    await app._observe_history_order(order=order, **params)
    assert obs["scope"].account_id == "copy1"


async def test_observe_history_order_uses_network_profile_scope():
    app, order, params, obs = _observe_app(network_name="MAINNET")
    await app._observe_history_order(order=order, **params)
    assert obs["scope"].environment == "mainnet"


async def test_on_master_critical_does_not_block_ingest_loop_and_recovers_asynchronously():
    started, release, reasons, consumed = asyncio.Event(), asyncio.Event(), [], []
    app = _boundary_app(ready=True)
    app.stop_event, app._ingest_queue = asyncio.Event(), asyncio.Queue(maxsize=16)
    app._pending_generations, app._master_recovery_reason, app._master_recovery_task = {}, "", None

    async def _consume(env: MasterIngestEnvelope) -> None:
        et = str(env.raw.get("e", ""))
        consumed.append(et)
        if et == "MARGIN_CALL":
            await on_master_critical(app, "margin_call")

    async def _establish(reason: str) -> bool:
        reasons.append(reason)
        started.set()
        await release.wait()
        app.projector.dirty_symbols = frozenset()
        app._entry_admission_ready = app._ready = True
        app._stream_ready.set()
        return True

    app._consume, app._establish_master_boundary = _consume, _establish
    app._ensure_master_recovery_task = lambda: ensure_master_recovery_task(app)
    app._master_recovery_loop = lambda: master_recovery_loop(app)
    app._ingest_queue.put_nowait(MasterIngestEnvelope({"e": "MARGIN_CALL", "E": 1}, 1, 1.0))
    app._ingest_queue.put_nowait(MasterIngestEnvelope({"e": "ORDER_TRADE_UPDATE", "E": 2}, 1, 1.0))
    task = asyncio.create_task(ingest_loop(app))
    try:
        await asyncio.wait_for(app._ingest_queue.join(), timeout=1.0)
        assert consumed == ["MARGIN_CALL", "ORDER_TRADE_UPDATE"] and app._ingest_queue.empty()
        assert not app._ready and not app._entry_admission_ready and not app._stream_ready.is_set()
        assert app.projector.dirty_symbols == frozenset({"*"})
        await asyncio.wait_for(started.wait(), timeout=1.0)
        assert reasons == ["critical:margin_call"]
        release.set()
        await asyncio.wait_for(app._master_recovery_task, timeout=1.0)
        assert app._ready and app.projector.dirty_symbols == frozenset()
    finally:
        app.stop_event.set()
        task.cancel()
        with suppress(asyncio.CancelledError):
            await task


async def test_master_recovery_loop_emits_critical_notification_on_critical_failure():
    reasons, notifs = [], []
    app = App.__new__(App)
    app.stop_event, app._master_recovery_requested = asyncio.Event(), asyncio.Event()
    app._master_recovery_requested.set()
    app._master_recovery_reason, app._notification_token = "critical:margin_call", "tok-1"

    async def _fail(_reason: str) -> bool:
        raise TimeoutError("exchange timeout")

    app._establish_master_boundary = _fail
    app._set_master_not_ready = lambda r: _ret(reasons.append(r))
    app._emit_notification = lambda **kw: _ret(notifs.append(kw))
    await master_recovery_loop(app)
    assert len(reasons) == 1 and reasons[0].startswith("critical-resnapshot:margin_call:")
    assert len(notifs) == 1 and notifs[0]["kind"] == "engine.critical_recovery"
    assert notifs[0]["severity"] is NotificationSeverity.CRITICAL


async def test_establish_master_boundary_drains_active_executor_mutation_and_still_fails_closed():
    class _Exec:
        def __init__(self) -> None:
            self._locks = {"copyc1": asyncio.Lock()}

        async def wait_until_idle(self, aid: str) -> None:
            async with self._locks.setdefault(aid, asyncio.Lock()):
                return

    def _make(ex: _Exec, in_flight: list[dict[str, str]]) -> App:
        st = SimpleNamespace(set_flag=lambda _k, _v: _ret(), clear_degraded=lambda: _ret())
        rec = SimpleNamespace(
            reconcile=lambda _s, reason="": _ret(ReconcileReport(per_account={"copyc1": 0}))
        )
        app = _boundary_app(ready=False, settings=st, reconciler=rec, executor=ex)
        app._record_sweep_failures = lambda _r: _ret([])
        app._unsettled_for = lambda aids: _ret([r for r in in_flight if r["account_id"] in aids])
        app._sweep_hold_reason = lambda _r: _ret(None)
        app._emit_notification = lambda **_kw: _ret()
        return app

    live_if, live_ex = [{"account_id": "copyc1", "status": "SENDING"}], _Exec()
    live_app = _make(live_ex, live_if)

    async def _finish() -> None:
        async with live_ex._locks["copyc1"]:
            await asyncio.sleep(0.02)
            live_if.clear()

    holder = asyncio.create_task(_finish())
    await asyncio.sleep(0)
    assert await live_app._establish_master_boundary("periodic-snapshot") is True
    await holder

    orphan = _make(_Exec(), [{"account_id": "copyc1", "status": "SENDING"}])
    with pytest.raises(RuntimeError, match="close-only follower reconciliation incomplete"):
        await orphan._establish_master_boundary("periodic-snapshot")
