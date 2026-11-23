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
from copytradeaster.aster.shadow import ShadowExchange
from copytradeaster.config import Settings
from copytradeaster.domain.models import AccountState, ActionKind, ExecutionAction
from copytradeaster.notifications.models import NotificationEvent, NotificationSeverity
from copytradeaster.trading.coordinator import FollowerRuntime
from copytradeaster.trading.reconciler import ReconcileReport
from copytradeaster.trading.registry import FollowerRegistry
from copytradeaster.trading.snapshots import FollowerSnapshotStore


def cfg(*, shadow_enabled: bool, rest: str = TESTNET_REST_URL, ws: str = TESTNET_WS_URL):
    return SimpleNamespace(
        shadow_accounts_enabled=shadow_enabled,
        rest_base_url=rest,
        ws_user_base=ws,
    )


def account(
    account_id: str,
    *,
    role: str = "follower",
    enabled: int = 1,
    execution_mode: str = "REAL",
) -> dict:
    return {
        "id": account_id,
        "role": role,
        "enabled": enabled,
        "execution_mode": execution_mode,
    }


def test_disabled_shadow_row_does_not_block_restart():
    validate_shadow_boot(
        cfg(shadow_enabled=False, rest="https://lookalike.invalid", ws="wss://main.invalid/ws"),
        [account("main", role="master"), account("shadow-old", enabled=0, execution_mode="SHADOW")],
    )


def test_enabled_shadow_requires_exact_official_testnet_urls():
    validate_shadow_boot(
        cfg(shadow_enabled=True),
        [account("main", role="master"), account("shadow-1", execution_mode="SHADOW")],
    )
    with pytest.raises(RuntimeError, match="official Aster testnet"):
        validate_shadow_boot(
            cfg(
                shadow_enabled=True,
                rest="https://fapi.asterdex-testnet.com.evil.example",
            ),
            [account("main", role="master"), account("shadow-1", execution_mode="SHADOW")],
        )
    with pytest.raises(RuntimeError, match="official Aster testnet"):
        validate_shadow_boot(
            cfg(shadow_enabled=True, ws="wss://fstream.asterdex.com/ws"),
            [account("main", role="master"), account("shadow-1", execution_mode="SHADOW")],
        )


def test_runtime_factory_keeps_shadow_off_real_client():
    app = App.__new__(App)
    app.cfg = cfg(shadow_enabled=True)
    app.shadow_exchange = ShadowExchange(hedge=False)
    real_client = object()
    app._make_client = lambda: real_client

    shadow = app.runtime_for_row(account("shadow-1", execution_mode="SHADOW"))
    real = app.runtime_for_row(account("copyc1"))

    assert shadow.client is app.shadow_exchange
    assert shadow.execution_mode == "SHADOW"
    assert real.client is real_client
    assert real.execution_mode == "REAL"


@pytest.mark.asyncio
async def test_stop_is_concurrent_safe_and_closes_resources_once(tmp_path):
    app = App(
        Settings(
            encryption_key="ab" * 32,
            db_path=tmp_path / "app.sqlite3",
            log_path=tmp_path / "logs" / "app.log",
        )
    )
    calls = {"http": 0, "db": 0}

    async def close_http():
        calls["http"] += 1

    async def close_db():
        calls["db"] += 1

    app.http.aclose = close_http
    app.db.close = close_db
    app._ready = True

    await asyncio.gather(app.stop(), app.stop(), app.stop())
    await app.stop()

    assert calls == {"http": 1, "db": 1}
    assert app._ready is False
    assert app.stop_event.is_set()
    assert app._sweep_task is None
    assert app._ingest_task is None
    assert app._heartbeat_task is None
    assert app._stream_task is None
    assert app._leverage_task is None


@pytest.mark.asyncio
async def test_stop_stops_live_leverage_worker_before_closing_resources(tmp_path):
    """The leverage worker is a managed task: a live one must be stopped and
    awaited BEFORE the shared HTTP/DB resources close (review finding: the
    second task_names assignment used to drop it)."""
    app = App(
        Settings(
            encryption_key="ab" * 32,
            db_path=tmp_path / "app.sqlite3",
            log_path=tmp_path / "logs" / "app.log",
        )
    )
    order: list[str] = []

    async def worker():
        try:
            await app.stop_event.wait()
        finally:
            order.append("leverage-stopped")

    app._leverage_task = asyncio.create_task(worker())

    async def close_http():
        order.append("http-closed")

    async def close_db():
        order.append("db-closed")

    app.http.aclose = close_http
    app.db.close = close_db
    app._ready = True

    await app.stop()

    assert app._leverage_task is None
    assert "leverage-stopped" in order
    assert order.index("leverage-stopped") < order.index("db-closed")


@pytest.mark.asyncio
async def test_reopen_paused_admission_never_enables_durable_entry_gate(tmp_path):
    app = App(
        Settings(
            encryption_key="ab" * 32,
            db_path=tmp_path / "pause.sqlite3",
            log_path=tmp_path / "logs" / "pause.log",
        )
    )
    await app.db.connect()
    await app.db.migrate()
    observed: list[str | None] = []

    async def open_admission():
        observed.append(await app.settings.get_flag("allow_new_entries"))

    app.coordinator.open_generation_admission = open_admission
    await app.settings.set_flag("allow_new_entries", "false")
    await app.reopen_entries_while_paused()

    assert observed == ["false"]
    assert await app.settings.get_flag("allow_new_entries") == "false"

    await app.settings.set_flag("allow_new_entries", "true")
    with pytest.raises(RuntimeError, match="entries are enabled"):
        await app.reopen_entries_while_paused()
    assert observed == ["false"]
    await app.stop()


class _FlatCoordinator:
    def __init__(self):
        self.snapshot_calls = 0
        self.invalidated = False

    async def snapshot_follower_locked(self, runtime):
        if self.invalidated:
            raise AssertionError("credential cache was invalidated; no second snapshot allowed")
        self.snapshot_calls += 1
        return AccountState(runtime.account_id, Decimal(0), {}, [])


class _NoopCommands:
    async def in_flight(self):
        return []


class _NoopExecutor:
    @asynccontextmanager
    async def mutation_context(self, account_id):
        del account_id
        yield


def _lifecycle_test_app():
    app = App.__new__(App)
    app.follower_registry = FollowerRegistry([FollowerRuntime("copyc1", object(), identity=None)])
    app.coordinator = _FlatCoordinator()
    app.commands = _NoopCommands()
    app.executor = _NoopExecutor()
    return app


@pytest.mark.asyncio
async def test_unpublish_after_commit_does_not_resnapshot_after_cache_invalidation():
    app = _lifecycle_test_app()
    coordinator = app.coordinator

    async with app.follower_lifecycle("copyc1") as lifecycle:
        await lifecycle.assert_safe_to_remove()
        coordinator.invalidated = True  # simulated durable commit/cache removal
        removed = await lifecycle.unpublish_after_commit()

    assert removed.account_id == "copyc1"
    assert coordinator.snapshot_calls == 1
    assert app.follower_registry.get("copyc1") is None


@pytest.mark.asyncio
async def test_unpublish_after_commit_requires_recorded_precondition():
    app = _lifecycle_test_app()

    async with app.follower_lifecycle("copyc1") as lifecycle:
        with pytest.raises(RuntimeError, match="successful assert_safe_to_remove"):
            await lifecycle.unpublish_after_commit()

    assert app.follower_registry.get("copyc1") is not None


@pytest.mark.asyncio
async def test_app_accepts_structured_notifier_callback_and_emits_explicit_event(tmp_path):
    events: list[NotificationEvent] = []

    async def collect(event: NotificationEvent) -> None:
        events.append(event)

    app = App(
        Settings(
            encryption_key="ab" * 32,
            db_path=tmp_path / "notify.sqlite3",
            log_path=tmp_path / "logs" / "notify.log",
        ),
        collect,
    )
    await app._emit_notification(
        event_key="app:test:ready",
        kind="engine.ready",
        severity=NotificationSeverity.INFO,
        text="plain ready",
        account_id="copyc1",
    )
    await app.stop()

    assert events[0].event_key == "app:test:ready"
    assert events[0].account_id == "copyc1"
    assert events[0].kind == "engine.ready"
    assert events[0].severity == NotificationSeverity.INFO
    assert events[0].text == "plain ready"


@pytest.mark.asyncio
async def test_app_confirmation_isolated_notifier_failure_still_starts_postfill():
    class BrokenNotifier:
        async def emit(self, event):
            del event
            raise RuntimeError("outbox unavailable")

    class Coordinator:
        def __init__(self):
            self.confirmed = []

        async def on_command_confirmed(self, account_id, action):
            self.confirmed.append((account_id, action))

    app = App.__new__(App)
    app.notifier = BrokenNotifier()
    app.coordinator = Coordinator()
    action = ExecutionAction(
        kind=ActionKind.MARKET_OPEN,
        symbol="BTCUSDT",
        payload={"symbol": "BTCUSDT"},
        client_order_id="ct-test",
        replaces_client_order_id=None,
        priority=1,
    )

    await app._on_confirmed("copyc1", action, "abc123")

    assert app.coordinator.confirmed == [("copyc1", action)]


def test_app_composes_leverage_control_plane(tmp_path):
    """The coordinator must read leverage from the shared RAM control-plane,
    never from per-client TTL caches on the trading path."""
    from copytradeaster.trading.leverage import LeverageManager

    app = App(
        Settings(
            encryption_key="ab" * 32,
            db_path=tmp_path / "lev.sqlite3",
            log_path=tmp_path / "logs" / "lev.log",
        )
    )
    assert isinstance(app.leverage, LeverageManager)
    assert app.coordinator._leverage is app.leverage  # noqa: SLF001
    assert app.leverage._symbols == tuple(  # noqa: SLF001
        dict.fromkeys(s.strip().upper() for s in app.cfg.symbol_whitelist)
    )


def test_master_entry_admission_requires_ready_connected_and_clean_projection():
    app = App.__new__(App)
    app._entry_admission_ready = True
    app._stream_connected = True
    app.cfg = SimpleNamespace(max_followers=10)
    app.follower_registry = FollowerRegistry()
    app.projector = SimpleNamespace(dirty_symbols=frozenset())
    assert app._master_entry_admitted() is True

    app.projector.dirty_symbols = frozenset({"BTCUSDT"})
    assert app._master_entry_admitted() is False

    app.projector.dirty_symbols = frozenset()
    app._stream_connected = False
    assert app._master_entry_admitted() is False

    app._stream_connected = True
    app._entry_admission_ready = False
    assert app._master_entry_admitted() is False


@pytest.mark.asyncio
async def test_successful_master_boundary_republishes_system_state_after_degraded_clears():
    """A follower snapshot sampled while the master boundary is fail-closed
    must not be the browser's last word after the same boundary proves READY.

    Dashboard/Positions/Status derive global readiness from app_state, not AccountState.
    The recovery therefore needs a presentation invalidation even when the
    follower state itself didn't change and no extra Aster read is warranted.
    """

    sequence: list[tuple] = []

    class SettingsDouble:
        async def set_flag(self, key, value):
            sequence.append(("flag", key, value))

        async def clear_degraded(self):
            sequence.append(("clear-degraded",))

    class ProjectorDouble:
        state = object()

        def __init__(self):
            self.generation = 0
            self.dirty_symbols = frozenset()

        async def rebuild_full(self, client, account_id):
            del client
            assert account_id == "main"
            self.generation += 1
            self.dirty_symbols = frozenset()

        def mark_dirty(self, *symbols):
            self.dirty_symbols = frozenset(symbols)

    class ReconcilerDouble:
        async def reconcile(self, state, reason):
            del state, reason
            return ReconcileReport(per_account={"copyc1": 0}, authoritative=True)

    app = App.__new__(App)
    app.master_client = object()
    app.projector = ProjectorDouble()
    app.reconciler = ReconcilerDouble()
    app.settings = SettingsDouble()
    app.follower_registry = FollowerRegistry([FollowerRuntime("copyc1", object(), identity=None)])
    app.follower_snapshots = FollowerSnapshotStore()
    app.follower_snapshots.publish(
        AccountState(
            account_id="copyc1",
            available_usdt=Decimal("1000"),
            positions={},
            open_orders=[],
        )
    )
    original = app.follower_snapshots.get("copyc1")
    assert original is not None
    app.follower_snapshots.subscribe(
        lambda publication: sequence.append(
            (
                "snapshot",
                publication.source,
                publication.resources,
                publication.captured_at,
            )
        )
    )
    app._stream_connected = True
    app._stream_epoch = 1
    app._master_event_seq = 0
    app._entry_admission_ready = True
    app._stream_ready = asyncio.Event()
    app._stream_ready.set()
    app._ready = True
    app._master_boundary_active = False
    app._master_boundary_lock = asyncio.Lock()
    app._master_recovery_requested = asyncio.Event()
    app._notification_token = "live-state-boundary"

    async def no_failures(report):
        del report
        return []

    async def no_unsettled(account_ids):
        del account_ids
        return []

    async def converged(report):
        del report
        return None

    app._record_sweep_failures = no_failures
    app._unsettled_for = no_unsettled
    app._sweep_hold_reason = converged

    assert await app._establish_master_boundary("periodic-snapshot") is True

    clear_index = sequence.index(("clear-degraded",))
    recovery = [item for item in sequence[clear_index + 1 :] if item[0] == "snapshot"]
    assert recovery == [
        (
            "snapshot",
            "system-state",
            frozenset({"dashboard", "positions", "status"}),
            original.captured_at,
        )
    ]


@pytest.mark.asyncio
async def test_stream_startup_timeout_selects_real_rest_fallback(monkeypatch):
    app = App.__new__(App)
    app._stream_ready = asyncio.Event()
    app._notification_token = "test-token"
    events: list[NotificationEvent] = []

    async def collect(event_key, kind, severity, text, account_id=None):
        events.append(
            NotificationEvent(
                event_key=event_key,
                kind=kind,
                severity=severity,
                text=text,
                account_id=account_id,
            )
        )

    app._emit_notification = collect
    monkeypatch.setattr(app_module, "STREAM_READY_TIMEOUT_S", 0.001)

    assert await app._wait_for_stream_startup() is False
    assert events[0].kind == "engine.stream_fallback"
    assert events[0].account_id == "main"


def test_ingest_overflow_marks_dropped_symbol_dirty_and_requests_recovery():
    app = App.__new__(App)
    app.projector = SimpleNamespace(generation=7)
    app._ingest_queue = asyncio.Queue(maxsize=1)
    app._ingest_dropped = 0
    marked: list[tuple[dict, str]] = []
    app._mark_master_dirty = lambda raw, reason: marked.append((raw, reason))

    first = {"e": "ORDER_TRADE_UPDATE", "E": 1, "o": {"s": "BTCUSDT", "x": "TRADE"}}
    second = {"e": "ORDER_TRADE_UPDATE", "E": 2, "o": {"s": "ETHUSDT", "x": "TRADE"}}
    app._enqueue(first)
    app._enqueue(second)

    assert app._ingest_dropped == 1
    assert marked == [(first, "ingest-overflow")]
    queued = app._ingest_queue.get_nowait()
    assert queued.raw == second
    assert queued.generation == 7


@pytest.mark.asyncio
async def test_ingest_backlog_age_matches_master_freshness_boundary(monkeypatch):
    """`== 5s` stays valid; `> 5s` is stale and requires a REST boundary."""
    app = App.__new__(App)
    applied: list[tuple[dict, int]] = []
    marked: list[tuple[dict, str]] = []

    class Projector:
        async def apply_raw(self, raw, *, generation):
            applied.append((raw, generation))

    app.projector = Projector()
    app._mark_master_dirty = lambda raw, reason: marked.append((raw, reason))
    monkeypatch.setattr(app_module.time, "monotonic", lambda: 100.0)
    at_boundary = {"e": "ACCOUNT_UPDATE", "E": 1}
    over_boundary = {"e": "ACCOUNT_UPDATE", "E": 2}

    await app._consume(
        MasterIngestEnvelope(
            raw=at_boundary,
            generation=3,
            received_at=100.0 - MASTER_INGEST_MAX_AGE_S,
        )
    )
    await app._consume(
        MasterIngestEnvelope(
            raw=over_boundary,
            generation=3,
            received_at=100.0 - MASTER_INGEST_MAX_AGE_S - 0.001,
        )
    )

    assert applied == [(at_boundary, 3)]
    assert marked == [(over_boundary, "ingest-backlog-stale")]


def _observe_app(*, network_name: str = "TESTNET"):
    from copytradeaster.aster.models import OrderDTO
    from tests.unit.aster.test_trading_api import ORDER_RESPONSE

    app = App.__new__(App)
    app.cfg = SimpleNamespace(
        dry_run=False,
        network_profile=SimpleNamespace(name=network_name),
    )
    app.follower_registry = SimpleNamespace(
        get=lambda account_id: SimpleNamespace(execution_mode="REAL")
    )
    observed = {}

    async def observe_order(scope, order, *, kind, command_key, observed_at):
        observed["scope"] = scope

    app.history = SimpleNamespace(observe_order=observe_order)
    app.history_mark_dirty = None
    order = OrderDTO.model_validate({**ORDER_RESPONSE, "symbol": "BTCUSDT"})
    params = {"account_id": "copy1", "command_key": "cmd-1", "kind": "MARKET_OPEN"}
    return app, order, params, observed


@pytest.mark.asyncio
async def test_observe_history_order_marks_symbol_dirty():
    app, order, params, observed = _observe_app()
    hints = []
    app.history_mark_dirty = lambda a, e, s: hints.append((a, e, s))
    await app._observe_history_order(order=order, **params)
    assert observed["scope"].account_id == "copy1"
    assert hints == [("copy1", "testnet", "BTCUSDT")]


@pytest.mark.asyncio
async def test_observe_history_order_survives_broken_hint():
    app, order, params, observed = _observe_app()

    def broken(account_id, environment, symbol):
        raise RuntimeError("hint sink down")

    app.history_mark_dirty = broken
    await app._observe_history_order(order=order, **params)
    assert observed["scope"].account_id == "copy1"


@pytest.mark.asyncio
async def test_observe_history_order_uses_network_profile_scope():
    app, order, params, observed = _observe_app(network_name="MAINNET")
    await app._observe_history_order(order=order, **params)
    assert observed["scope"].environment == "mainnet"


@pytest.mark.asyncio
async def test_on_master_critical_does_not_block_ingest_loop_and_recovers_asynchronously():
    """on_master_critical returns immediately off ingest_loop so queued frames are never starved."""
    from copytradeaster.trading.master_boundary import (
        MasterIngestEnvelope,
        ensure_master_recovery_task,
        ingest_loop,
        master_recovery_loop,
        on_master_critical,
    )

    boundary_started = asyncio.Event()
    release_boundary = asyncio.Event()
    boundary_reasons: list[str] = []
    consumed_events: list[str] = []

    class _Projector:
        def __init__(self) -> None:
            self.dirty_symbols: frozenset[str] = frozenset()

        def mark_dirty(self, *symbols: str) -> None:
            self.dirty_symbols = frozenset(symbols or ("*",))

    app = App.__new__(App)
    app.stop_event = asyncio.Event()
    app._ingest_queue = asyncio.Queue(maxsize=16)
    app._pending_generations = {}
    app._entry_admission_ready = True
    app._ready = True
    app._stream_ready = asyncio.Event()
    app._stream_ready.set()
    app._master_boundary_active = False
    app._master_recovery_requested = asyncio.Event()
    app._master_recovery_reason = ""
    app._master_recovery_task = None
    app.projector = _Projector()

    async def _consume(envelope: MasterIngestEnvelope) -> None:
        event_type = str(envelope.raw.get("e", ""))
        consumed_events.append(event_type)
        if event_type == "MARGIN_CALL":
            await on_master_critical(app, "margin_call")

    async def _establish_master_boundary(reason: str) -> bool:
        boundary_reasons.append(reason)
        boundary_started.set()
        await release_boundary.wait()
        app.projector.dirty_symbols = frozenset()
        app._entry_admission_ready = True
        app._ready = True
        app._stream_ready.set()
        return True

    app._consume = _consume
    app._establish_master_boundary = _establish_master_boundary
    app._ensure_master_recovery_task = lambda: ensure_master_recovery_task(app)
    app._master_recovery_loop = lambda: master_recovery_loop(app)

    app._ingest_queue.put_nowait(
        MasterIngestEnvelope(raw={"e": "MARGIN_CALL", "E": 1}, generation=1, received_at=1.0)
    )
    app._ingest_queue.put_nowait(
        MasterIngestEnvelope(raw={"e": "ORDER_TRADE_UPDATE", "E": 2}, generation=1, received_at=1.0)
    )

    ingest_task = asyncio.create_task(ingest_loop(app))
    try:
        # Both envelopes drain immediately even while establish_master_boundary is still blocked!
        await asyncio.wait_for(app._ingest_queue.join(), timeout=1.0)
        assert consumed_events == ["MARGIN_CALL", "ORDER_TRADE_UPDATE"]
        assert app._ingest_queue.empty() is True
        # Fail-closed took effect immediately before boundary finished.
        assert app._ready is False
        assert app._entry_admission_ready is False
        assert app._stream_ready.is_set() is False
        assert app.projector.dirty_symbols == frozenset({"*"})

        await asyncio.wait_for(boundary_started.wait(), timeout=1.0)
        assert boundary_reasons == ["critical:margin_call"]
        release_boundary.set()
        assert app._master_recovery_task is not None
        await asyncio.wait_for(app._master_recovery_task, timeout=1.0)
        assert app._ready is True
        assert app.projector.dirty_symbols == frozenset()
    finally:
        app.stop_event.set()
        ingest_task.cancel()
        with suppress(asyncio.CancelledError):
            await ingest_task


@pytest.mark.asyncio
async def test_master_recovery_loop_emits_critical_notification_on_critical_failure():
    from copytradeaster.notifications.models import NotificationSeverity
    from copytradeaster.trading.master_boundary import master_recovery_loop

    not_ready_reasons: list[str] = []
    notifications: list[dict] = []

    app = App.__new__(App)
    app.stop_event = asyncio.Event()
    app._master_recovery_requested = asyncio.Event()
    app._master_recovery_requested.set()
    app._master_recovery_reason = "critical:margin_call"
    app._notification_token = "tok-1"

    async def _fail_boundary(_reason: str) -> bool:
        raise TimeoutError("exchange timeout")

    async def _set_not_ready(reason: str) -> None:
        not_ready_reasons.append(reason)

    async def _emit_notification(**kwargs) -> None:
        notifications.append(kwargs)

    app._establish_master_boundary = _fail_boundary
    app._set_master_not_ready = _set_not_ready
    app._emit_notification = _emit_notification

    await master_recovery_loop(app)
    assert len(not_ready_reasons) == 1
    assert not_ready_reasons[0].startswith("critical-resnapshot:margin_call:")
    assert len(notifications) == 1
    assert notifications[0]["kind"] == "engine.critical_recovery"
    assert notifications[0]["severity"] is NotificationSeverity.CRITICAL


@pytest.mark.asyncio
async def test_establish_master_boundary_drains_active_executor_mutation_and_still_fails_closed():
    """R3: wait for active executor lock before failing; orphaned unsettled still raises."""
    from copytradeaster.trading.reconciler import ReconcileReport

    class _FakeExecutor:
        def __init__(self) -> None:
            self._locks: dict[str, asyncio.Lock] = {"copyc1": asyncio.Lock()}

        async def wait_until_idle(self, account_id: str) -> None:
            async with self._locks.setdefault(account_id, asyncio.Lock()):
                return

    class _Projector:
        state = object()
        generation = 0
        dirty_symbols: frozenset[str] = frozenset()

        def mark_dirty(self, *symbols: str) -> None:
            self.dirty_symbols = frozenset(symbols)

        async def rebuild_full(self, _client, _account_id: str) -> None:
            self.generation += 1
            self.dirty_symbols = frozenset()

    class _Reconciler:
        async def reconcile(self, _state, reason: str = ""):
            del reason
            return ReconcileReport(per_account={"copyc1": 0})

    class _Settings:
        async def set_flag(self, _key: str, _value: str) -> None:
            return None

        async def clear_degraded(self) -> None:
            return None

    def _make_app(executor: _FakeExecutor, in_flight: list[dict[str, str]]) -> App:
        app = App.__new__(App)
        app.master_client = object()
        app.projector = _Projector()
        app.reconciler = _Reconciler()
        app.executor = executor
        app.settings = _Settings()
        app._stream_connected = True
        app._stream_epoch = 1
        app._master_event_seq = 0
        app._entry_admission_ready = False
        app._stream_ready = asyncio.Event()
        app._ready = False
        app._master_boundary_active = False
        app._master_boundary_lock = asyncio.Lock()
        app._master_recovery_requested = asyncio.Event()
        app._notification_token = "r3-test"

        async def _no_failures(_report):
            return []

        async def _unsettled(account_ids: set[str]):
            return [row for row in in_flight if row["account_id"] in account_ids]

        async def _converged(_report):
            return None

        async def _noop_notify(**_kwargs):
            return None

        app._record_sweep_failures = _no_failures
        app._unsettled_for = _unsettled
        app._sweep_hold_reason = _converged
        app._emit_notification = _noop_notify
        return app

    # Case 1: live concurrent PLACE_STOP holds executor lock and confirms 20ms later.
    live_in_flight = [{"account_id": "copyc1", "status": "SENDING"}]
    live_exec = _FakeExecutor()
    live_app = _make_app(live_exec, live_in_flight)

    async def _finish_stop() -> None:
        async with live_exec._locks["copyc1"]:
            await asyncio.sleep(0.02)
            live_in_flight.clear()

    holder = asyncio.create_task(_finish_stop())
    await asyncio.sleep(0)  # let holder acquire the executor lock
    assert await live_app._establish_master_boundary("periodic-snapshot") is True
    await holder

    # Case 2: orphaned SENDING row (no active lock) still fails closed immediately.
    orphan_app = _make_app(_FakeExecutor(), [{"account_id": "copyc1", "status": "SENDING"}])
    with pytest.raises(RuntimeError, match="close-only follower reconciliation incomplete"):
        await orphan_app._establish_master_boundary("periodic-snapshot")
