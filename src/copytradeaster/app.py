"""Application composition root. Boot order is fixed by docs/ARCHITECTURE.md §12."""

from __future__ import annotations

import asyncio
import contextlib
import time
import uuid
from collections.abc import Callable
from typing import Any

import httpx

from copytradeaster.aster.models import OrderDTO
from copytradeaster.aster.rate_limits import RateLimits
from copytradeaster.aster.shadow import ShadowExchange
from copytradeaster.aster.trading_api import AsterClient
from copytradeaster.bridge import runtime as _br
from copytradeaster.bridge.server import SignalBridgeServer
from copytradeaster.bridge.source import SignalBridgeSource
from copytradeaster.config import Settings
from copytradeaster.credentials.service import SqliteCredentials
from copytradeaster.logging_utils import get_logger, safe_fragment
from copytradeaster.master.projector import MasterDelta, MasterProjector, MasterState
from copytradeaster.metrics import EngineMetrics
from copytradeaster.notifications.console import ConsoleNotifier
from copytradeaster.notifications.formatter import format_confirmed_action
from copytradeaster.notifications.models import NotificationEvent, NotificationSeverity
from copytradeaster.notifications.protocol import NotificationCallback, Notifier, as_notifier
from copytradeaster.storage import repositories as sr
from copytradeaster.storage.database import Database
from copytradeaster.storage.episodes import EpisodeRepository
from copytradeaster.storage.events import EventRepository
from copytradeaster.storage.history import HistoryRepository, HistoryScope
from copytradeaster.trading import bootstrap as _boot
from copytradeaster.trading import follower_lifecycle as _fl
from copytradeaster.trading import master_boundary as _mb
from copytradeaster.trading.builder_attribution import BuilderAttributionProvider
from copytradeaster.trading.coordinator import Coordinator, FollowerRuntime
from copytradeaster.trading.executor import Executor
from copytradeaster.trading.leverage import LeverageManager
from copytradeaster.trading.reconciler import Reconciler, ReconcileReport
from copytradeaster.trading.registry import FollowerRegistry
from copytradeaster.trading.snapshots import FollowerSnapshotStore

log = get_logger(__name__)
CLOCK_DRIFT_MAX_MS, STOP_STEP_TIMEOUT_S, STOP_TOTAL_TIMEOUT_S = 2000, 5.0, 30.0
MASTER_RESNAPSHOT_EVERY_SWEEPS, MASTER_BOUNDARY_MAX_PASSES = 4, 3
MASTER_INGEST_MAX_AGE_S, INGEST_QUEUE_MAX, STREAM_READY_TIMEOUT_S = 5.0, 1000, 30.0
BOOT_CONCURRENCY, HTTP_MAX_CONNECTIONS, HTTP_MAX_KEEPALIVE_CONNECTIONS = 12, 150, 64
BRIDGE_CATALOG_ACCOUNT = _br.BRIDGE_CATALOG_ACCOUNT
UNKNOWN_SYMBOL_FILTER_REFRESH_COOLDOWN_S = _br.UNKNOWN_SYMBOL_FILTER_REFRESH_COOLDOWN_S
_BridgeCatalogClient = _br.BridgeCatalogClient

DeltaDispatcher, MasterIngestEnvelope = _mb.DeltaDispatcher, _mb.MasterIngestEnvelope
FollowerLifecycle, validate_shadow_boot = _fl.FollowerLifecycle, _fl.validate_shadow_boot
TESTNET_REST_URL, TESTNET_WS_URL = _fl.TESTNET_REST_URL, _fl.TESTNET_WS_URL


class App:
    """Composition root wiring database, Aster clients, projector, coordinator, and reconciler."""

    def __init__(
        self,
        cfg: Settings,
        notifier: Notifier | NotificationCallback | None = None,
        *,
        db: Database | None = None,
        bridge_port: int | None = None,
        bridge_clock: Callable[[], float] | None = None,
    ) -> None:
        s, c = self, cfg
        s.cfg, s._notification_token = c, uuid.uuid4().hex[:16]
        s.notifier = as_notifier(ConsoleNotifier() if notifier is None else notifier)
        d = s.db = Database(c.db_path) if db is None else db
        m = s.metrics = EngineMetrics()
        lim = httpx.Limits(
            max_connections=HTTP_MAX_CONNECTIONS,
            max_keepalive_connections=HTTP_MAX_KEEPALIVE_CONNECTIONS,
        )
        s.http = httpx.AsyncClient(timeout=httpx.Timeout(10.0), limits=lim)
        s.limiter = RateLimits(
            c.weight_limit_per_min, c.orders_limit_per_min, c.orders_limit_per_10s, metrics=m
        )
        cid = c.network_profile.trading_chain_id
        s.credentials = SqliteCredentials(d, c.encryption_key_bytes(), trading_chain_id=cid)
        s.settings, s.events = sr.SettingsRepo(d), sr.MasterEventRepo(d)
        s.trades, s.links = sr.CopyTradeRepo(d), sr.OrderLinkRepo(d)
        s.commands, s.nonces = sr.CommandRepo(d), sr.NonceStore(d)
        s.basis, s.accounts = sr.SyncBasisRepo(d), sr.AccountRepo(d)
        s.reentry_prompts = sr.ReentryPromptRepo(d)
        s.validations, s.history = sr.AgentValidationRepo(d), HistoryRepository(d)
        s.episodes, s.user_events = EpisodeRepository(d), EventRepository(d)
        s.history_mark_dirty = s.history_live_publish = None
        s.follower_registry = FollowerRegistry(max_real_followers=c.max_followers)
        s.follower_snapshots = FollowerSnapshotStore()
        s.shadow_exchange = ShadowExchange(
            hedge=c.position_mode == "HEDGE",
            auto_trigger_conditionals=c.shadow_auto_trigger_conditionals,
        )
        s.builder_attribution = BuilderAttributionProvider(
            accounts=s.accounts,
            validations=s.validations,
            credentials=s.credentials,
            builder_address=c.builder_address,
            builder_name=c.builder_name,
            max_fee_rate=c.max_fee_rate,
        )
        ex_args = (s._client_for, s.commands, s.links, {})
        s.executor = Executor(
            *ex_args,
            settings=s.settings,
            on_confirmed=s._on_confirmed,
            attribution_provider=s.builder_attribution,
            builder_invalidator=s.accounts.clear_builder_snapshot,
            order_observer=s._observe_history_order,
        )
        s.master_client = s._make_client()
        s._delta_dispatcher = DeltaDispatcher(s._on_delta)
        proj_args = (s.events, s.trades, s.links, s.settings, s._on_projector_delta)
        s.projector = MasterProjector(*proj_args, on_critical=s._on_master_critical)
        is_bridge = c.master_source == "signal_bridge"
        s.bridge_source: SignalBridgeSource | None = None
        s.bridge_server: SignalBridgeServer | None = None
        _br.init_bridge(s, bridge_port=bridge_port, bridge_clock=bridge_clock)
        s.leverage = LeverageManager(
            client_for=s._leverage_client_for if is_bridge else s._client_for,
            symbols=tuple(sym for sym in c.symbol_whitelist if sym != "*"),
            accounts=s._real_follower_ids,
            catalog_account=BRIDGE_CATALOG_ACCOUNT if is_bridge else "main",
            mutation_context=s.executor.mutation_context,
            operator_max_leverage=c.operator_max_leverage,
        )
        c_core = (s.follower_registry, s.settings, s.executor, s.trades, s.links)
        c_cfg = (s._filters, s.settings, c.symbol_whitelist, c.fee_buffer_pct, c.working_type)
        s.coordinator = Coordinator(
            *c_core,
            *c_cfg,
            stale_master_ms=(c.bridge_stale_seconds * 1000 if is_bridge else 5000),
            notifier=s.notifier,
            basis=s.basis,
            snapshot_symbols=set(c.follower_snapshot_symbols) or None,
            leverage=s.leverage,
            entry_admission=s._master_entry_admitted,
            operator_max_leverage=c.operator_max_leverage,
            max_total_risk_pct=c.max_total_risk_pct,
            snapshot_observer=s.follower_snapshots.publish,
            sizing_mode=c.sizing_mode,
            allow_naked_positions=c.allow_naked_positions,
            allow_dynamic_symbols=c.dynamic_symbols_enabled,
            deposit_share_margin_cap=c.deposit_share_margin_cap,
            margin_sync_min_delta_usdt=c.margin_sync_min_delta_usdt,
            reentry_prompt_enabled=c.reentry_prompt_enabled,
            reentry_prompts=s.reentry_prompts,
            auto_reentry_on_stop_out=c.auto_reentry_on_stop_out,
            auto_reentry_max_attempts_per_episode=c.auto_reentry_max_attempts_per_episode,
            auto_reentry_cooldown_s=c.auto_reentry_cooldown_s,
        )
        s.reconciler = Reconciler(s.coordinator, metrics=m)
        s.stream: Any = None
        s.stop_event, s._stream_ready = asyncio.Event(), asyncio.Event()
        s._master_recovery_requested = asyncio.Event()
        s._master_boundary_lock, s._stop_lock = asyncio.Lock(), asyncio.Lock()
        s._ingest_queue: asyncio.Queue[MasterIngestEnvelope] = asyncio.Queue(INGEST_QUEUE_MAX)
        s._pending_generations: dict[int, int] = {}
        s._filters_cache: dict[str, Any] = {}
        s._filters_refresh_lock = asyncio.Lock()
        s._unknown_symbol_filter_refresh_at = 0.0
        s._master_recovery_reason = "master-dirty"
        s._stream_connected = s._entry_admission_ready = s._ready = False
        s._master_boundary_active = s._stop_complete = s._bridge_stale_notified = False
        s._bridge_watchdog_interval_s = min(max(c.bridge_stale_seconds / 3.0, 0.2), 5.0)
        s._stream_epoch = s._ingest_dropped = s._master_event_seq = 0
        s._stream_connect_count = s._stream_reconnect_count = 0
        s._master_recovery_task = s._ingest_task = s._sweep_task = None
        s._heartbeat_task = s._stream_task = s._leverage_task = s._stop_task = None
        s._bridge_watchdog_task = None

    _mark_master_dirty = _mb.mark_master_dirty
    _on_delta = _mb.on_delta
    _on_master_critical = _mb.on_master_critical
    _record_sweep_failures = _mb.record_sweep_failures
    _sweep_hold_reason = _mb.sweep_hold_reason
    _sync_shadow_marks = _mb.sync_shadow_marks
    _refresh_filters_cache = _br.refresh_filters_cache
    _maybe_refresh_filters_for_symbols = _br.maybe_refresh_filters_for_symbols
    _fetch_bridge_alias_mark = _br.fetch_bridge_alias_mark
    _bridge_follower_snapshot = _br.bridge_follower_snapshot
    _on_bridge_contact = _br.on_bridge_contact
    _check_bridge_health = _br.check_bridge_health
    _bridge_watchdog_loop = _br.bridge_watchdog_loop
    runtime_for_row = _fl.runtime_for_row
    new_real_follower_runtime = _fl.new_real_follower_runtime
    register_follower = _fl.register_follower
    unregister_follower = _fl.unregister_follower
    follower_lifecycle = _fl.follower_lifecycle_cm

    def _make_client(self) -> AsterClient:
        c, cr = self.cfg, self.credentials
        return AsterClient(
            self.http, c.rest_base_url, self.limiter, cr, cr, self.nonces, dry_run=c.dry_run
        )

    def _real_follower_ids(self) -> list[str]:
        return [
            f.account_id for f in self.follower_registry.snapshot() if f.execution_mode == "REAL"
        ]

    def _is_signal_bridge_mode(self) -> bool:
        return getattr(getattr(self, "cfg", None), "master_source", "aster_ws") == "signal_bridge"

    def _master_state(self) -> MasterState:
        source = getattr(self, "bridge_source", None)
        if self._is_signal_bridge_mode() and source is not None:
            return source.state
        return self.projector.state

    def _leverage_client_for(self, account_id: str):
        if account_id == BRIDGE_CATALOG_ACCOUNT:
            return _BridgeCatalogClient(self)
        return self._client_for(account_id)

    def _client_for(self, account_id: str) -> AsterClient:
        if account_id == "main":
            return self.master_client
        if (fr := self.follower_registry.get(account_id)) is not None:
            return fr.client
        raise KeyError(f"unknown account {account_id!r} - refusing to route to master")

    def _filters(self) -> dict[str, Any]:
        return self._filters_cache

    def _master_entry_admitted(self) -> bool:
        cap_ok = len(self._real_follower_ids()) <= self.cfg.max_followers
        if self._is_signal_bridge_mode():
            src = getattr(self, "bridge_source", None)
            return (
                self._entry_admission_ready
                and cap_ok
                and src is not None
                and src.is_fresh()
                and src.stream_is_live
            )
        return (
            self._entry_admission_ready
            and cap_ok
            and self._stream_connected
            and not self.projector.dirty_symbols
        )

    async def _observe_history_order(
        self, account_id: str, command_key: str, kind: str, order: OrderDTO
    ) -> None:
        fr = self.follower_registry.get(account_id)
        if self.cfg.dry_run or account_id == "main" or fr is None:
            return
        env = "shadow" if fr.execution_mode == "SHADOW" else self.cfg.network_profile.name.lower()
        sc = HistoryScope(account_id, env)
        await self.history.observe_order(
            sc, order, kind=kind, command_key=command_key, observed_at=order.update_time
        )
        if (hook := self.history_mark_dirty) is not None:
            try:
                hook(account_id, env, order.symbol)
            except Exception:
                log.warning("history dirty hint failed account_id=%s", account_id)

    async def _emit_notification(self, **kw: Any) -> None:
        ev = NotificationEvent(**kw)
        try:
            if (notifier := getattr(self, "notifier", None)) is not None:
                await notifier.emit(ev)
        except Exception:
            log.exception(
                "notification enqueue failed (event_key=%s kind=%s)", ev.event_key, ev.kind
            )

    async def _bootstrap_position_modes(self) -> None:
        await _boot.bootstrap_position_modes(self, boot_concurrency=BOOT_CONCURRENCY)

    async def _wait_for_stream_startup(self) -> bool:
        return await _boot.wait_for_stream_startup(self, timeout_s=STREAM_READY_TIMEOUT_S)

    async def start(self) -> None:
        await _boot.start_app(self, CLOCK_DRIFT_MAX_MS, MASTER_RESNAPSHOT_EVERY_SWEEPS, now_ms)

    async def run_until_stopped(self) -> None:
        try:
            await self.start()
            await self.stop_event.wait()
        finally:
            await self.stop()

    async def stop(self) -> None:
        """Idempotent, concurrent-safe teardown for READY and partial boots."""
        if not hasattr(self, "_stop_lock"):
            self._stop_lock = asyncio.Lock()
        async with self._stop_lock:
            if (task := getattr(self, "_stop_task", None)) is None:
                coro = _boot.stop_app_impl(self, STOP_STEP_TIMEOUT_S)
                task = self._stop_task = asyncio.create_task(coro)
        try:
            await asyncio.wait_for(asyncio.shield(task), timeout=STOP_TOTAL_TIMEOUT_S)
        except TimeoutError:
            log.error("stop timed out after %ss; teardown continues", STOP_TOTAL_TIMEOUT_S)

    async def _consume(self, envelope: MasterIngestEnvelope) -> None:
        await _mb.consume_envelope(self, envelope, time.monotonic, MASTER_INGEST_MAX_AGE_S)

    def _enqueue(self, raw: dict, *, received_at: float | None = None) -> None:
        _mb.enqueue_master_event(self, raw, received_at, time.monotonic)

    async def _on_stream_connected(self) -> None:
        self._stream_connect_count += 1
        self._stream_epoch = getattr(self, "_stream_epoch", 0) + 1
        self._stream_connected = True
        self.projector.mark_dirty("*")
        await self._establish_master_boundary("stream-connected")

    async def _publish_master_ready(
        self, *, was_ready: bool, stream_epoch: int, event_seq: int
    ) -> bool:
        return await _mb.publish_master_ready(self, was_ready, stream_epoch, event_seq)

    async def _establish_master_boundary(self, reason: str) -> bool:
        return await _mb.establish_master_boundary(self, reason, MASTER_BOUNDARY_MAX_PASSES)

    async def _on_projector_delta(self, delta: MasterDelta) -> None:
        if (disp := getattr(self, "_delta_dispatcher", None)) is not None:
            disp.enqueue(delta)
        else:
            await self._on_delta(delta)

    def _sync_bridge_state_to_projector(self, state: MasterState) -> None:
        if (projector := getattr(self, "projector", None)) is not None:
            projector.state = state

    async def _on_bridge_delta(self, delta: MasterDelta) -> None:
        if self.stop_event.is_set():
            return
        if (disp := getattr(self, "_delta_dispatcher", None)) is not None:
            disp.enqueue(delta)
        else:
            await self._on_delta(delta)

    async def wait_master_deltas(self, timeout_s: float = 10.0) -> None:
        if (disp := getattr(self, "_delta_dispatcher", None)) is not None:
            await disp.wait_idle(timeout_s=timeout_s)

    async def drain_master_deltas(self) -> None:
        if (disp := getattr(self, "_delta_dispatcher", None)) is not None:
            await disp.drain_and_fence()

    async def _on_confirmed(self, account_id: str, action, command_key: str | None = None) -> None:
        sa = safe_fragment(account_id)
        if command_key is not None:
            ek = f"command:{safe_fragment(command_key, 'unknown')}"
        else:
            sk = safe_fragment(getattr(action.kind, "value", action.kind))
            ek = f"command:unknown:{sa}:{sk}:{safe_fragment(getattr(action, 'symbol', 'symbol'))}"
        txt, sev = format_confirmed_action(action, account_id=account_id), NotificationSeverity.INFO
        await self._emit_notification(
            event_key=ek, kind="execution.confirmed", severity=sev, account_id=account_id, text=txt
        )
        try:
            await self.coordinator.on_command_confirmed(account_id, action)
        except Exception:
            log.exception("post-fill admission failed (account_id=%s key=%s)", sa, ek)

    @property
    def ready(self) -> bool:
        return self._ready

    @property
    def followers(self) -> list[FollowerRuntime]:
        return list(self.follower_registry.snapshot())

    @followers.setter
    def followers(self, value: list[FollowerRuntime]) -> None:
        if hasattr(self, "coordinator"):
            raise RuntimeError("App.follower_registry is immutable after composition")
        self.follower_registry = FollowerRegistry(value)

    async def pause_entries(self, timeout_s: float = 5.0) -> None:
        await self.coordinator.pause_barrier(timeout_s=timeout_s)

    async def resume_entries(self) -> None:
        await self.coordinator.resume_after_pause()

    async def reopen_entries_while_paused(self) -> None:
        if await self.settings.get_flag("allow_new_entries") != "false":
            raise RuntimeError("cannot reopen paused admission while entries are enabled")
        await self.coordinator.open_generation_admission()

    def _require_follower(self, account_id: str) -> FollowerRuntime:
        if (rt := self.follower_registry.get(account_id)) is None:
            raise KeyError(f"follower runtime {account_id!r} not found")
        return rt

    async def snapshot_follower(self, account_id: str):
        return await self.coordinator.snapshot_follower(self._require_follower(account_id))

    async def reconcile_follower(self, account_id: str, reason: str = "application"):
        self._require_follower(account_id)
        if self._is_signal_bridge_mode() and (
            self.bridge_source is None or not self.bridge_source.has_initial_state
        ):
            return ReconcileReport(per_account={account_id: 0}, authoritative=False)
        st = self._master_state().snapshot_copy()
        return await self.reconciler.reconcile(st, account_ids=[account_id], reason=reason)

    async def reconcile_all(self, reason: str = "application"):
        if self._is_signal_bridge_mode() and (
            self.bridge_source is None or not self.bridge_source.has_initial_state
        ):
            per = {fr.account_id: 0 for fr in self.follower_registry.snapshot()}
            return ReconcileReport(per_account=per, authoritative=False)
        return await self.reconciler.reconcile(self._master_state().snapshot_copy(), reason=reason)

    def metrics_snapshot(self) -> dict:
        if (m := getattr(self, "metrics", None)) is None:
            return {}
        if (q := getattr(self, "_ingest_queue", None)) is not None:
            pend = getattr(self, "_pending_generations", None) or ()
            with contextlib.suppress(Exception):
                m.set_ingest(q.qsize(), len(pend), getattr(self, "_ingest_dropped", 0))
        with contextlib.suppress(Exception):
            pf = getattr(getattr(self, "coordinator", None), "_postfill_tasks", None) or ()
            m.set_postfill_pending(len(pf))
        return m.snapshot()


def now_ms() -> int:
    return int(time.time() * 1000)
