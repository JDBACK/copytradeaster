"""Application composition root. Boot order is fixed by docs/ARCHITECTURE.md §12."""

from __future__ import annotations

import asyncio
import contextlib
import json
import time
import uuid
from collections.abc import Callable, Iterable
from contextlib import asynccontextmanager
from decimal import Decimal
from typing import Any

import httpx

from copytradeaster.aster.models import OrderDTO
from copytradeaster.aster.rate_limits import RateLimits
from copytradeaster.aster.shadow import ShadowExchange
from copytradeaster.aster.trading_api import AsterClient
from copytradeaster.aster.user_stream import UserStream
from copytradeaster.bridge.server import SignalBridgeServer
from copytradeaster.bridge.source import SignalBridgeSource
from copytradeaster.config import Settings
from copytradeaster.credentials.service import SqliteCredentials
from copytradeaster.domain.models import PosSide, isolated_collateral
from copytradeaster.logging_utils import (
    DEFAULT_LOG_PATH,
    error_category,
    get_logger,
    safe_fragment,
    setup_logging,
)
from copytradeaster.master.projector import MasterDelta, MasterProjector, MasterState
from copytradeaster.metrics import EngineMetrics
from copytradeaster.notifications.console import ConsoleNotifier
from copytradeaster.notifications.formatter import format_confirmed_action
from copytradeaster.notifications.models import NotificationEvent, NotificationSeverity
from copytradeaster.notifications.protocol import NotificationCallback, Notifier, as_notifier
from copytradeaster.storage.database import Database
from copytradeaster.storage.episodes import EpisodeRepository
from copytradeaster.storage.events import EventRepository
from copytradeaster.storage.history import HistoryRepository, HistoryScope
from copytradeaster.storage.repositories import (
    AccountRepo,
    AgentValidationRepo,
    CommandRepo,
    CopyTradeRepo,
    MasterEventRepo,
    NonceStore,
    OrderLinkRepo,
    ReentryPromptRepo,
    SettingsRepo,
    SyncBasisRepo,
)
from copytradeaster.trading.builder_attribution import BuilderAttributionProvider
from copytradeaster.trading.coordinator import Coordinator, FollowerRuntime
from copytradeaster.trading.executor import Executor, resolve_boot_unknowns
from copytradeaster.trading.follower_lifecycle import (
    TESTNET_REST_URL,
    TESTNET_WS_URL,
    FollowerLifecycle,
    check_mainnet_file_hygiene,
    disable_core_dumps,
    follower_lifecycle_cm,
    new_real_follower_runtime,
    register_follower,
    replace_follower,
    runtime_for_row,
    unregister_follower,
    validate_shadow_boot,
)
from copytradeaster.trading.leverage import LeverageManager
from copytradeaster.trading.master_boundary import (
    DeltaDispatcher,
    MasterIngestEnvelope,
    consume_envelope,
    enqueue_master_event,
    ensure_master_recovery_task,
    establish_master_boundary,
    ingest_loop,
    mark_master_dirty,
    master_recovery_loop,
    on_delta,
    on_master_critical,
    periodic_sweep,
    publish_master_ready,
    publish_system_state_change,
    reachable_followers,
    record_sweep_failures,
    release_pending_generation,
    set_master_not_ready,
    sweep_hold_reason,
    sweep_snapshot_scope,
    unsettled_for,
)
from copytradeaster.trading.reconciler import Reconciler, ReconcileReport
from copytradeaster.trading.registry import FollowerRegistry
from copytradeaster.trading.snapshots import FollowerSnapshotStore

log = get_logger(__name__)
CLOCK_DRIFT_MAX_MS = 2000
STOP_STEP_TIMEOUT_S = 5.0
STOP_TOTAL_TIMEOUT_S = 30.0
MASTER_RESNAPSHOT_EVERY_SWEEPS = 4
UNKNOWN_SYMBOL_FILTER_REFRESH_COOLDOWN_S = 60.0
MASTER_BOUNDARY_MAX_PASSES = 3
MASTER_INGEST_MAX_AGE_S = 5.0
INGEST_QUEUE_MAX = 1000
STREAM_READY_TIMEOUT_S = 30.0
BOOT_CONCURRENCY = 12
HTTP_MAX_CONNECTIONS = 150
HTTP_MAX_KEEPALIVE_CONNECTIONS = 64
BRIDGE_CATALOG_ACCOUNT = "__bridge_catalog__"

# Backward-compatible private aliases.
_safe_fragment = safe_fragment
_error_category = error_category
_disable_core_dumps = disable_core_dumps
_check_mainnet_file_hygiene = check_mainnet_file_hygiene


class _BridgeCatalogClient:
    """Resolve signed leverageBracket probes through an active follower in signal_bridge mode."""

    def __init__(self, app: App) -> None:
        self._app = app

    async def leverage_bracket(self, _account_id: str, symbol: str):
        followers = self._app.follower_registry.snapshot()
        ordered = sorted(followers, key=lambda fr: 0 if fr.execution_mode == "REAL" else 1)
        if not ordered:
            raise KeyError("no follower account available for leverage catalog")
        last_exc: Exception | None = None
        for fr in ordered:
            try:
                return await fr.client.leverage_bracket(fr.account_id, symbol)
            except Exception as exc:  # noqa: BLE001 - try next available follower
                last_exc = exc
        assert last_exc is not None
        raise last_exc


class App:
    def __init__(
        self,
        cfg: Settings,
        notifier: Notifier | NotificationCallback | None = None,
        *,
        db: Database | None = None,
        bridge_port: int | None = None,
        bridge_clock: Callable[[], float] | None = None,
    ) -> None:
        self.cfg = cfg
        self.notifier = as_notifier(notifier if notifier is not None else ConsoleNotifier())
        self._notification_token = uuid.uuid4().hex[:16]
        self.db = db if db is not None else Database(cfg.db_path)
        self.metrics = EngineMetrics()
        self.http = httpx.AsyncClient(
            timeout=httpx.Timeout(10.0),
            limits=httpx.Limits(
                max_connections=HTTP_MAX_CONNECTIONS,
                max_keepalive_connections=HTTP_MAX_KEEPALIVE_CONNECTIONS,
            ),
        )
        self.limiter = RateLimits(
            cfg.weight_limit_per_min,
            cfg.orders_limit_per_min,
            cfg.orders_limit_per_10s,
            metrics=self.metrics,
        )
        self.credentials = SqliteCredentials(
            self.db,
            cfg.encryption_key_bytes(),
            trading_chain_id=cfg.network_profile.trading_chain_id,
        )
        self.settings = SettingsRepo(self.db)
        self.events = MasterEventRepo(self.db)
        self.trades = CopyTradeRepo(self.db)
        self.links = OrderLinkRepo(self.db)
        self.commands = CommandRepo(self.db)
        self.history = HistoryRepository(self.db)
        self.episodes = EpisodeRepository(self.db)
        self.user_events = EventRepository(self.db)
        self.history_mark_dirty = None
        self.history_live_publish = None
        self.nonces = NonceStore(self.db)
        self.basis = SyncBasisRepo(self.db)
        self.reentry_prompts = ReentryPromptRepo(self.db)
        self.follower_registry = FollowerRegistry(max_real_followers=cfg.max_followers)
        self.follower_snapshots = FollowerSnapshotStore()
        self.shadow_exchange = ShadowExchange(
            hedge=cfg.position_mode == "HEDGE",
            auto_trigger_conditionals=cfg.shadow_auto_trigger_conditionals,
        )
        self.accounts = AccountRepo(self.db)
        self.validations = AgentValidationRepo(self.db)
        self.builder_attribution = BuilderAttributionProvider(
            accounts=self.accounts,
            validations=self.validations,
            credentials=self.credentials,
            builder_address=cfg.builder_address,
            builder_name=cfg.builder_name,
            max_fee_rate=cfg.max_fee_rate,
        )
        self.executor = Executor(
            self._client_for,
            self.commands,
            self.links,
            {},
            settings=self.settings,
            on_confirmed=self._on_confirmed,
            attribution_provider=self.builder_attribution,
            builder_invalidator=self.accounts.clear_builder_snapshot,
            order_observer=self._observe_history_order,
        )
        self.master_client = self._make_client()
        self._delta_dispatcher = DeltaDispatcher(self._on_delta)
        self.projector = MasterProjector(
            self.events,
            self.trades,
            self.links,
            self.settings,
            self._on_projector_delta,
            on_critical=self._on_master_critical,
        )
        is_bridge = cfg.master_source == "signal_bridge"
        self.bridge_source: SignalBridgeSource | None = None
        self.bridge_server: SignalBridgeServer | None = None
        if is_bridge:
            bridge_token = cfg.bridge_token_value()
            if cfg.position_mode != "HEDGE":
                raise ValueError("CT_MASTER_SOURCE=signal_bridge requires CT_POSITION_MODE=HEDGE")
            from copytradeaster.bridge.source import parse_bridge_symbol_aliases

            self.bridge_source = SignalBridgeSource(
                trades=self.trades,
                on_delta=self._on_bridge_delta,
                stale_seconds=float(cfg.bridge_stale_seconds),
                on_state_change=self._sync_bridge_state_to_projector,
                on_contact=self._on_bridge_contact,
                clock=bridge_clock or time.monotonic,
                symbol_aliases=parse_bridge_symbol_aliases(cfg.bridge_symbol_aliases),
                known_symbols_provider=lambda: self._filters().keys(),
                live_mark_provider=self._fetch_bridge_alias_mark,
                settings=self.settings,
            )
            self.bridge_server = SignalBridgeServer(
                self.bridge_source,
                token=bridge_token,
                host=cfg.bridge_bind_host,
                port=cfg.bridge_port if bridge_port is None else bridge_port,
                follower_snapshot_provider=self._bridge_follower_snapshot,
            )
            self._bridge_snapshot_refresh_at: dict[str, float] = {}
        elif cfg.bridge_enabled:
            log.warning("CT_BRIDGE_ENABLED=true is ignored while CT_MASTER_SOURCE=aster_ws")
        self.leverage = LeverageManager(
            client_for=self._leverage_client_for if is_bridge else self._client_for,
            symbols=tuple(s for s in cfg.symbol_whitelist if s != "*"),
            accounts=self._real_follower_ids,
            catalog_account=BRIDGE_CATALOG_ACCOUNT if is_bridge else "main",
            mutation_context=self.executor.mutation_context,
            operator_max_leverage=cfg.operator_max_leverage,
        )
        self.coordinator = Coordinator(
            followers=self.follower_registry,
            settings=self.settings,
            executor=self.executor,
            trades=self.trades,
            links=self.links,
            filters_provider=self._filters,
            app_flags=self.settings,
            symbol_whitelist=cfg.symbol_whitelist,
            fee_buffer_pct=cfg.fee_buffer_pct,
            working_type=cfg.working_type,
            stale_master_ms=(cfg.bridge_stale_seconds * 1000 if is_bridge else 5000),
            notifier=self.notifier,
            basis=self.basis,
            snapshot_symbols=set(cfg.follower_snapshot_symbols) or None,
            leverage=self.leverage,
            entry_admission=self._master_entry_admitted,
            operator_max_leverage=cfg.operator_max_leverage,
            max_total_risk_pct=cfg.max_total_risk_pct,
            snapshot_observer=self.follower_snapshots.publish,
            sizing_mode=cfg.sizing_mode,
            allow_naked_positions=cfg.allow_naked_positions,
            allow_dynamic_symbols=cfg.dynamic_symbols_enabled,
            deposit_share_margin_cap=cfg.deposit_share_margin_cap,
            margin_sync_min_delta_usdt=cfg.margin_sync_min_delta_usdt,
            reentry_prompt_enabled=cfg.reentry_prompt_enabled,
            reentry_prompts=self.reentry_prompts,
            auto_reentry_on_stop_out=cfg.auto_reentry_on_stop_out,
            auto_reentry_max_attempts_per_episode=cfg.auto_reentry_max_attempts_per_episode,
            auto_reentry_cooldown_s=cfg.auto_reentry_cooldown_s,
        )
        self.reconciler = Reconciler(self.coordinator, metrics=self.metrics)
        self.stream: UserStream | None = None
        self.stop_event = asyncio.Event()
        self._stream_ready = asyncio.Event()
        self._stream_connected = False
        self._stream_epoch = 0
        self._entry_admission_ready = False
        self._ingest_queue: asyncio.Queue[MasterIngestEnvelope] = asyncio.Queue(
            maxsize=INGEST_QUEUE_MAX
        )
        self._ingest_dropped = 0
        self._pending_generations: dict[int, int] = {}
        self._master_event_seq = 0
        self._master_boundary_active = False
        self._master_recovery_requested = asyncio.Event()
        self._master_recovery_reason = "master-dirty"
        self._master_recovery_task: asyncio.Task | None = None
        self._master_boundary_lock = asyncio.Lock()
        self._ingest_task: asyncio.Task | None = None
        self._sweep_task: asyncio.Task | None = None
        self._heartbeat_task: asyncio.Task | None = None
        self._stream_task: asyncio.Task | None = None
        self._leverage_task: asyncio.Task | None = None
        self._bridge_watchdog_task: asyncio.Task | None = None
        self._bridge_watchdog_interval_s = min(max(cfg.bridge_stale_seconds / 3.0, 0.2), 5.0)
        self._bridge_stale_notified = False
        self._filters_cache: dict = {}
        self._filters_refresh_lock = asyncio.Lock()
        self._unknown_symbol_filter_refresh_at = 0.0
        self._ready = False
        self._stream_connect_count = 0
        self._stream_reconnect_count = 0
        self._stop_lock = asyncio.Lock()
        self._stop_task: asyncio.Task | None = None
        self._stop_complete = False

    # --- construction helpers ---------------------------------------------------

    def _make_client(self) -> AsterClient:
        return AsterClient(
            http=self.http,
            base_url=self.cfg.rest_base_url,
            limiter=self.limiter,
            identities=self.credentials,
            keys=self.credentials,
            nonces=self.nonces,
            dry_run=self.cfg.dry_run,
        )

    def _real_follower_ids(self) -> list[str]:
        return [
            fr.account_id for fr in self.follower_registry.snapshot() if fr.execution_mode == "REAL"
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
        """Fail closed: an unknown account must NEVER route to the master."""
        if account_id == "main":
            return self.master_client
        fr = self.follower_registry.get(account_id)
        if fr is not None:
            return fr.client
        raise KeyError(f"unknown account {account_id!r} - refusing to route to master")

    def _filters(self) -> dict:
        return self._filters_cache

    async def _refresh_filters_cache(self, *, force: bool = False) -> bool:
        """Refresh cached exchangeInfo symbol filters best-effort without clobbering on error."""
        exchange_info_fn = getattr(self.master_client, "exchange_info", None)
        if not callable(exchange_info_fn):
            return False
        async with self._filters_refresh_lock:
            try:
                try:
                    info = await exchange_info_fn(force=force)
                except TypeError:
                    info = await exchange_info_fn()
                tradable = info.tradable_filters()
            except Exception as exc:  # noqa: BLE001 - preserve last good cache on transient error
                log.warning("exchangeInfo filter refresh failed: %s", error_category(exc))
                return False
            if tradable:
                self._filters_cache = tradable
                return True
            return False

    async def _maybe_refresh_filters_for_symbols(self, symbols: Iterable[str]) -> bool:
        """Rate-limited on-demand exchangeInfo refresh when dynamic mode sees an unlisted symbol."""
        if not (self.cfg.allow_dynamic_symbols or "*" in self.cfg.symbol_whitelist):
            return False
        missing = [
            sym
            for raw in symbols
            if (sym := str(raw or "").strip().upper())
            and sym != "*"
            and sym not in self._filters_cache
        ]
        if not missing:
            return False
        now = time.monotonic()
        if (
            self._unknown_symbol_filter_refresh_at > 0.0
            and now - self._unknown_symbol_filter_refresh_at
            < UNKNOWN_SYMBOL_FILTER_REFRESH_COOLDOWN_S
        ):
            return False
        self._unknown_symbol_filter_refresh_at = now
        return await self._refresh_filters_cache(force=True)

    async def _fetch_bridge_alias_mark(self, symbol: str) -> Decimal | None:
        sym = symbol.strip().upper()
        prices = await self.master_client.mark_prices([sym])
        return prices.get(sym)

    async def _bridge_follower_snapshot(
        self,
        account_id: str | None = None,
        refresh: bool = False,
    ) -> dict[str, Any] | None:
        """Build a read-only follower snapshot for the Signal Bridge live panel."""
        followers = self.follower_registry.snapshot()
        target_fr: FollowerRuntime | None = None
        if account_id:
            target_fr = self.follower_registry.get(account_id)
        else:
            real = [fr for fr in followers if fr.execution_mode == "REAL"]
            target_fr = real[0] if real else (followers[0] if followers else None)
        if target_fr is None:
            return None

        aid = target_fr.account_id
        cached = self.follower_snapshots.get(aid)
        now_mono = time.monotonic()
        last_ref = getattr(self, "_bridge_snapshot_refresh_at", {}).get(aid, 0.0)
        if cached is None or (refresh and (now_mono - last_ref) >= 2.0):
            try:
                scope = await self._sweep_snapshot_scope()
                await self.coordinator.snapshot_follower(
                    target_fr,
                    snapshot_scope=scope or (),
                    scoped_only=True,
                )
                if hasattr(self, "_bridge_snapshot_refresh_at"):
                    self._bridge_snapshot_refresh_at[aid] = time.monotonic()
                cached = self.follower_snapshots.get(aid)
            except Exception as exc:  # noqa: BLE001 - fall back to cached snapshot
                log.warning(
                    "bridge follower-snapshot refresh failed for %s: %s",
                    safe_fragment(aid),
                    error_category(exc),
                )
        if cached is None:
            return None

        state = cached.state
        positions_out: list[dict[str, Any]] = []
        upnl_sum = Decimal(0)
        used_margin_sum = Decimal(0)
        for key, pos in sorted(
            state.positions.items(),
            key=lambda kv: (kv[0].symbol, kv[0].pos_side.value),
        ):
            if pos.qty == 0:
                continue
            qty_abs = abs(pos.qty)
            if key.pos_side == PosSide.LONG:
                side_str = "Long"
            elif key.pos_side == PosSide.SHORT:
                side_str = "Short"
            else:
                side_str = "Long" if pos.qty > 0 else "Short"
            margin_mode_str = (
                "Cross" if (pos.margin_type or "").upper() == "CROSSED" else "Isolated"
            )
            collateral = isolated_collateral(pos)
            if collateral is None or collateral <= 0:
                lev = max(1, pos.leverage)
                collateral = qty_abs * pos.entry_price / Decimal(lev)
            used_margin_sum += collateral
            upnl_sum += pos.unrealized_profit
            positions_out.append(
                {
                    "symbol": key.symbol,
                    "side": side_str,
                    "margin_mode": margin_mode_str,
                    "leverage": int(pos.leverage),
                    "qty": format(qty_abs, "f"),
                    "margin_usdt": format(collateral, "f"),
                    "entry_price": format(pos.entry_price, "f"),
                    "mark_price": format(pos.mark_price, "f"),
                    "est_liq_price": (
                        format(pos.liquidation_price, "f")
                        if pos.liquidation_price is not None and pos.liquidation_price > 0
                        else "0"
                    ),
                    "unrealized_pnl_usdt": format(pos.unrealized_profit, "f"),
                    "tp_price": (
                        format(pos.take_profit.stop_price, "f")
                        if pos.take_profit is not None
                        else None
                    ),
                    "sl_price": (
                        format(pos.stop.stop_price, "f") if pos.stop is not None else None
                    ),
                }
            )

        equity = (
            state.equity_usdt
            if state.equity_usdt is not None
            else (state.available_usdt + used_margin_sum + upnl_sum)
        )
        wallet = equity - upnl_sum

        last_fill_note = ""
        try:
            recent_cmds = await self.commands.recent(20)
            for row in recent_cmds:
                if str(row["account_id"]) != aid or str(row["status"]) != "CONFIRMED":
                    continue
                kind = str(row["kind"])
                payload_raw = row["payload"]
                sym = ""
                detail = ""
                if isinstance(payload_raw, str) and payload_raw:
                    with contextlib.suppress(Exception):
                        pd = json.loads(payload_raw)
                        sym = str(pd.get("symbol") or "")
                        if kind in ("MARKET_OPEN", "MARKET_CLOSE") and pd.get("quantity"):
                            detail = f" {pd['quantity']}"
                        elif kind == "ADJUST_MARGIN" and pd.get("amount"):
                            sgn = "+" if str(pd.get("type", "1")) == "1" else "-"
                            detail = f" {sgn}${pd['amount']}"
                        elif kind in ("PLACE_STOP", "PLACE_TP") and pd.get("stopPrice"):
                            detail = f" @ {pd['stopPrice']}"
                last_fill_note = f"{kind} {sym}{detail}".strip()
                break
        except Exception:  # noqa: BLE001 - purely decorative note
            last_fill_note = ""

        is_mainnet = bool(self.cfg.network_profile.is_mainnet)
        return {
            "account_id": aid,
            "venue": "AsterDex Mainnet" if is_mainnet else "AsterDex Testnet",
            "is_mainnet": is_mainnet,
            "captured_at_utc": cached.captured_at.isoformat(),
            "available_usdt": format(state.available_usdt, "f"),
            "wallet_usdt": format(wallet, "f"),
            "equity_usdt": format(equity, "f"),
            "unrealized_pnl_usdt": format(upnl_sum, "f"),
            "last_fill_note": last_fill_note,
            "positions": positions_out,
        }

    def _master_entry_admitted(self) -> bool:
        if self._is_signal_bridge_mode():
            source = getattr(self, "bridge_source", None)
            return (
                self._entry_admission_ready
                and len(self._real_follower_ids()) <= self.cfg.max_followers
                and source is not None
                and source.is_fresh()
                and source.stream_is_live
            )
        return (
            self._entry_admission_ready
            and len(self._real_follower_ids()) <= self.cfg.max_followers
            and self._stream_connected
            and not self.projector.dirty_symbols
        )

    async def _observe_history_order(
        self,
        account_id: str,
        command_key: str,
        kind: str,
        order: OrderDTO,
    ) -> None:
        if self.cfg.dry_run or account_id == "main":
            return
        follower = self.follower_registry.get(account_id)
        if follower is None:
            return
        environment = (
            "shadow"
            if follower.execution_mode == "SHADOW"
            else self.cfg.network_profile.name.lower()
        )
        await self.history.observe_order(
            HistoryScope(account_id, environment),
            order,
            kind=kind,
            command_key=command_key,
            observed_at=order.update_time,
        )
        hook = self.history_mark_dirty
        if hook is not None:
            try:
                hook(account_id, environment, order.symbol)
            except Exception:  # noqa: BLE001 - a hint must never break trading
                log.warning("history dirty hint failed account_id=%s", account_id)

    async def _emit_notification(
        self,
        *,
        event_key: str,
        kind: str,
        severity: NotificationSeverity,
        text: str,
        account_id: str | None = None,
    ) -> None:
        event = NotificationEvent(
            event_key=event_key,
            account_id=account_id,
            kind=kind,
            severity=severity,
            text=text,
        )
        try:
            notifier = getattr(self, "notifier", None)
            if notifier is None:
                return
            await notifier.emit(event)
        except Exception:  # noqa: BLE001 - notification failure is isolated
            log.exception(
                "notification enqueue failed (event_key=%s kind=%s account_id=%s)",
                event.event_key,
                event.kind,
                event.account_id,
            )

    # --- boot & teardown --------------------------------------------------------

    async def _mainnet_preflight(self) -> None:
        from copytradeaster.onboarding.models import DirectOnboardingConfig
        from copytradeaster.onboarding.preflight import run_mainnet_preflight

        cfg = self.cfg
        account_ids = (
            list(self._real_follower_ids())
            if self._is_signal_bridge_mode()
            else ["main", *self._real_follower_ids()]
        )
        for account_id in account_ids:
            identity = self.credentials.identity(account_id)
            account = await self.db.fetchone("SELECT * FROM accounts WHERE id=?", (account_id,))
            builder = (
                cfg.builder_address
                if account is not None and account["identity_source"] == "builder"
                else ""
            )
            report = await run_mainnet_preflight(
                profile=cfg.network_profile,
                settings=cfg,
                reads=self._client_for(account_id),
                commands=self.commands,
                account_id=account_id,
                expected_signer_address=identity.signer,
                user_address=identity.user,
                agent_config=DirectOnboardingConfig.from_profile(
                    cfg.network_profile,
                    expected_egress_ips=tuple(cfg.aster_egress_ips),
                    require_agent_ip_whitelist=cfg.require_agent_ip_whitelist,
                    expected_position_mode=cfg.position_mode,
                ),
                builder_address=builder,
                builder_max_fee_rate=cfg.max_fee_rate,
                now_ms=now_ms,
            )
            if report.blocked:
                raise RuntimeError(
                    f"mainnet preflight {account_id}: {','.join(report.blocked_names())}"
                )
        check_mainnet_file_hygiene(cfg)

    async def _bootstrap_position_modes(self) -> None:
        cfg = self.cfg
        want_hedge = cfg.position_mode == "HEDGE"
        if not self._is_signal_bridge_mode():
            mode_is_hedge: bool | None = None
            try:
                mode_is_hedge = await self.master_client.get_position_mode("main")
            except Exception as exc:  # noqa: BLE001 - Testnet may fail account config reads
                if cfg.network_profile.is_mainnet:
                    raise RuntimeError("mainnet master position mode unreadable") from exc
                category = error_category(exc)
                log.warning(
                    "master position mode unavailable (%s); continuing fail-closed", category
                )
                await self._emit_notification(
                    event_key=f"warning:position-mode:main:{self._notification_token}:{category}",
                    kind="engine.position_mode",
                    severity=NotificationSeverity.WARN,
                    account_id="main",
                    text=(
                        "Не удалось проверить режим позиции master; торговые команды с "
                        f"несовместимым режимом будут отклонены биржей (категория: {category})."
                    ),
                )
            if mode_is_hedge is not None and mode_is_hedge != want_hedge:
                if cfg.network_profile.is_mainnet:
                    raise RuntimeError("mainnet master position mode changed after preflight")
                log.warning("position mode mismatch on master - setting %s", cfg.position_mode)
                await self.master_client.set_position_mode("main", want_hedge)

        real_followers = [fr for fr in self.followers if fr.execution_mode != "SHADOW"]
        if not real_followers:
            return
        boot_sem = asyncio.Semaphore(min(BOOT_CONCURRENCY, len(real_followers)))

        async def _bootstrap_follower_mode(fr: FollowerRuntime) -> None:
            async with boot_sem:
                try:
                    is_hedge = await fr.client.get_position_mode(fr.account_id)
                    if is_hedge != want_hedge:
                        if cfg.network_profile.is_mainnet:
                            raise RuntimeError("mainnet follower mode changed after preflight")
                        log.warning("position mode mismatch on %s - fixing", fr.account_id)
                        await fr.client.set_position_mode(fr.account_id, want_hedge)
                except Exception as exc:  # noqa: BLE001
                    if cfg.network_profile.is_mainnet:
                        raise RuntimeError(
                            f"mainnet follower mode unverified: {fr.account_id}"
                        ) from exc
                    category = error_category(exc)
                    log.error("bootstrap failed for %s: %s", fr.account_id, category)
                    await self._emit_notification(
                        event_key=(
                            f"warning:position-mode:{safe_fragment(fr.account_id)}:"
                            f"{self._notification_token}:{category}"
                        ),
                        kind="engine.position_mode",
                        severity=NotificationSeverity.WARN,
                        account_id=fr.account_id,
                        text=(
                            "Не удалось проверить режим позиции follower; требуется проверка "
                            f"(категория: {category})."
                        ),
                    )

        await asyncio.gather(*(_bootstrap_follower_mode(fr) for fr in real_followers))

    async def start(self) -> None:
        cfg = self.cfg
        disable_core_dumps()
        self._entry_admission_ready = False
        self._stream_connected = False
        self._stream_epoch = 0
        self._stream_ready.clear()
        self._ready = False
        setup_logging(
            cfg.log_level,
            log_path=getattr(cfg, "log_path", DEFAULT_LOG_PATH),
            max_bytes=getattr(cfg, "log_max_bytes", 10 * 1024 * 1024),
            backup_count=getattr(cfg, "log_backup_count", 5),
        )
        log.info("boot starting (db=%s dry_run=%s)", cfg.db_path, cfg.dry_run)

        if self.db.conn is None:
            await self.db.connect()
        await self.db.migrate()
        self._runtime_id = uuid.uuid4().hex
        await self.settings.start_runtime(self._runtime_id, now_ms())
        self._heartbeat_task = asyncio.create_task(self._heartbeat_loop())
        accounts = await AccountRepo_all(self.db)
        validate_shadow_boot(cfg, accounts)
        await self.credentials.load()
        followers = [
            self._runtime_for_row(row)
            for row in accounts
            if row["role"] == "follower" and int(row["enabled"])
        ]
        await self.follower_registry.load_at_boot(followers)

        server_ms = await self.master_client.server_time()
        drift = abs(server_ms - now_ms())
        if drift > CLOCK_DRIFT_MAX_MS:
            raise RuntimeError(f"clock drift {drift}ms exceeds {CLOCK_DRIFT_MAX_MS}ms")
        log.info("clock drift ok (%dms)", drift)

        resolved = await resolve_boot_unknowns(
            self._client_for,
            self.commands,
            self.links,
            order_observer=self._observe_history_order,
        )
        in_flight = await self.commands.in_flight()
        log.info(
            "boot resolution: confirmed=%d not_found=%d unresolved=%d",
            resolved.confirmed,
            resolved.failed_not_found,
            resolved.unresolved,
        )
        if in_flight or resolved.unresolved:
            await self.settings.set_flag("ready", "false")
            await self.settings.set_flag("degraded", f"boot-unresolved:{len(in_flight)}")
            await self._emit_notification(
                event_key=f"degraded:boot-unresolved:{self._notification_token}:{len(in_flight)}",
                kind="engine.degraded",
                severity=NotificationSeverity.WARN,
                text="Запуск остановлен: неразрешённые команды требуют восстановления.",
            )
            raise RuntimeError(
                f"boot recovery required: {len(in_flight)} in-flight command(s) unresolved"
            )

        if cfg.network_profile.is_mainnet:
            await self._mainnet_preflight()

        await self._bootstrap_position_modes()
        exchange_info = await self.master_client.exchange_info(force=True)
        self._filters_cache = exchange_info.tradable_filters()
        if self._is_signal_bridge_mode():
            try:
                await self.leverage.refresh_catalog()
            except Exception as exc:  # noqa: BLE001 - worker retries; entries stay gated
                log.warning("initial leverage catalog refresh failed: %s", error_category(exc))
            self._leverage_task = asyncio.create_task(self.leverage.run(self.stop_event))
            await self._set_master_not_ready("bridge-awaiting-initial-state")
            if self.bridge_server is None:
                raise RuntimeError("Signal Bridge server was not initialized")
            await self.bridge_server.start()
            self._bridge_watchdog_task = asyncio.create_task(self._bridge_watchdog_loop())
            self._sweep_task = asyncio.create_task(self._periodic_sweep())
            log.info(
                "signal bridge boot complete (close-only until first master-state; url=%s)",
                self.bridge_server.base_url,
            )
            return

        await self.projector.rebuild_full(self.master_client, "main")
        self._sync_shadow_marks()

        try:
            await self.leverage.refresh_catalog()
        except Exception as exc:  # noqa: BLE001 - worker retries; entries stay gated
            log.warning("initial leverage catalog refresh failed: %s", error_category(exc))

        await self._emit_notification(
            event_key=f"app:{self._notification_token}:startup-reconciliation",
            kind="engine.startup",
            severity=NotificationSeverity.INFO,
            text="Запущена стартовая сверка позиций.",
        )
        await self._record_sweep_failures(
            await self.reconciler.reconcile(self.projector.state, reason="startup")
        )
        self._leverage_task = asyncio.create_task(self.leverage.run(self.stop_event))

        self.stream = UserStream(
            client=self.master_client,
            account_id="main",
            ws_base=cfg.ws_user_base,
            keepalive_min=cfg.listenkey_keepalive_min,
            on_event=self._on_stream_event,
            on_reconnect=self._on_stream_reconnect,
            on_connected=self._on_stream_connected,
            on_disconnected=self._on_stream_disconnected,
        )
        self._ingest_task = asyncio.create_task(self._ingest_loop())
        self._stream_task = asyncio.create_task(self.stream.run(self.stop_event))
        stream_ready = await self._wait_for_stream_startup()
        self._sweep_task = asyncio.create_task(self._periodic_sweep())
        if not stream_ready:
            await self._set_master_not_ready("stream-startup-timeout")

    async def _wait_for_stream_startup(self) -> bool:
        try:
            await asyncio.wait_for(self._stream_ready.wait(), timeout=STREAM_READY_TIMEOUT_S)
        except TimeoutError:
            log.warning("master user stream unavailable; starting with authoritative REST polling")
            await self._emit_notification(
                event_key=f"warning:master-stream:{self._notification_token}:rest-fallback",
                kind="engine.stream_fallback",
                severity=NotificationSeverity.WARN,
                account_id="main",
                text=(
                    "Поток master временно недоступен; разрешена только уменьшающая "
                    "риск REST-сверка до post-connect snapshot."
                ),
            )
            return False
        return True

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
        if not hasattr(self, "_stop_task"):
            self._stop_task = None
        async with self._stop_lock:
            if self._stop_task is None:
                self._stop_task = asyncio.create_task(self._stop_impl())
            task = self._stop_task
        try:
            await asyncio.wait_for(asyncio.shield(task), timeout=STOP_TOTAL_TIMEOUT_S)
        except TimeoutError:
            log.error(
                "stop timed out after %ss; background teardown continues", STOP_TOTAL_TIMEOUT_S
            )

    @staticmethod
    async def _bounded(label: str, coro, timeout_s: float = STOP_STEP_TIMEOUT_S) -> None:
        try:
            await asyncio.wait_for(coro, timeout=timeout_s)
        except Exception as exc:  # noqa: BLE001 - teardown steps never propagate
            log.warning("stop step %s failed: %s", label, error_category(exc))

    async def _stop_impl(self) -> None:
        if getattr(self, "_stop_complete", False):
            return
        log.info("stopping...")
        try:
            self._ready = False
            self._entry_admission_ready = False
            self._stream_connected = False
            stop_event = getattr(self, "stop_event", None)
            if stop_event is not None:
                stop_event.set()
            bridge_server = getattr(self, "bridge_server", None)
            if bridge_server is not None:
                await self._bounded("bridge-server-stop", bridge_server.stop())
            dispatcher = getattr(self, "_delta_dispatcher", None)
            if dispatcher is not None:
                await self._bounded(
                    "drain-master-deltas",
                    dispatcher.drain_and_fence(close=True, timeout_s=STOP_STEP_TIMEOUT_S),
                )
            coordinator = getattr(self, "coordinator", None)
            if coordinator is not None:
                await self._bounded(
                    "close-generation-admission", coordinator.close_generation_admission()
                )
                await self._bounded(
                    "close-postfill-admission", coordinator.close_postfill_admission()
                )

            task_names = (
                "_bridge_watchdog_task",
                "_sweep_task",
                "_ingest_task",
                "_heartbeat_task",
                "_stream_task",
                "_leverage_task",
                "_master_recovery_task",
            )
            tasks = []
            for name in task_names:
                task = getattr(self, name, None)
                setattr(self, name, None)
                if task is not None:
                    task.cancel()
                    tasks.append(task)
            if tasks:
                await self._bounded(
                    "join-tasks",
                    asyncio.gather(*tasks, return_exceptions=True),
                )

            settings = getattr(self, "settings", None)
            if settings is not None:
                await self._bounded("ready-false", settings.set_flag("ready", "false"))
            if coordinator is not None:
                await self._bounded(
                    "drain-postfill",
                    coordinator.drain_postfill_tasks(),
                    timeout_s=STOP_STEP_TIMEOUT_S + 5.0,
                )
            if getattr(self, "stream", None) is not None:
                master_client = getattr(self, "master_client", None)
                close_key = getattr(master_client, "close_listen_key", None)
                if callable(close_key):
                    await self._bounded("close-listen-key", close_key("main"))
            http = getattr(self, "http", None)
            if http is not None:
                await self._bounded("http-close", http.aclose())
            db = getattr(self, "db", None)
            if db is not None:
                await self._bounded("db-close", db.close())
        finally:
            self._stop_complete = True
            log.info("stopped")

    async def _heartbeat_loop(self) -> None:
        interval = min(max(self.cfg.reconcile_interval_s / 2, 1.0), 10.0)
        while not self.stop_event.is_set():
            try:
                await asyncio.wait_for(self.stop_event.wait(), timeout=interval)
                return
            except TimeoutError:
                pass
            if not await self.settings.heartbeat(self._runtime_id, now_ms()):
                log.error("runtime lease changed; stopping stale process")
                self.stop_event.set()
                return

    # --- master boundary & ingest facades ---------------------------------------

    async def _consume(self, envelope: MasterIngestEnvelope) -> None:
        await consume_envelope(
            self, envelope, now_monotonic=time.monotonic, max_age_s=MASTER_INGEST_MAX_AGE_S
        )

    async def _on_stream_event(self, event) -> None:
        self._enqueue(event.raw, received_at=event.received_at)

    async def _on_stream_connected(self) -> None:
        self._stream_connect_count += 1
        self._stream_epoch = getattr(self, "_stream_epoch", 0) + 1
        self._stream_connected = True
        self.projector.mark_dirty("*")
        await self._establish_master_boundary("stream-connected")

    async def _on_stream_disconnected(self) -> None:
        self._stream_epoch = getattr(self, "_stream_epoch", 0) + 1
        self._stream_connected = False
        self.projector.mark_dirty("*")
        await self._set_master_not_ready("stream-disconnected")

    def _enqueue(self, raw: dict, *, received_at: float | None = None) -> None:
        enqueue_master_event(self, raw, received_at=received_at, now_monotonic=time.monotonic)

    def _mark_master_dirty(self, raw: dict, reason: str) -> None:
        mark_master_dirty(self, raw, reason)

    def _ensure_master_recovery_task(self) -> None:
        ensure_master_recovery_task(self)

    async def _master_recovery_loop(self) -> None:
        await master_recovery_loop(self)

    async def _set_master_not_ready(self, reason: str) -> None:
        await set_master_not_ready(self, reason)

    def _publish_system_state_change(self) -> None:
        publish_system_state_change(self)

    async def _publish_master_ready(
        self, *, was_ready: bool, stream_epoch: int, event_seq: int
    ) -> bool:
        return await publish_master_ready(
            self, was_ready=was_ready, stream_epoch=stream_epoch, event_seq=event_seq
        )

    @staticmethod
    def _reachable_followers(report) -> set[str]:
        return reachable_followers(report)

    async def _unsettled_for(self, account_ids: set[str]) -> list:
        return await unsettled_for(self, account_ids)

    async def _establish_master_boundary(self, reason: str) -> bool:
        return await establish_master_boundary(self, reason, max_passes=MASTER_BOUNDARY_MAX_PASSES)

    @staticmethod
    def _release_pending_generation(pending: dict[int, int], generation) -> None:
        release_pending_generation(pending, generation)

    async def _ingest_loop(self) -> None:
        await ingest_loop(self)

    async def _on_projector_delta(self, delta: MasterDelta) -> None:
        dispatcher = getattr(self, "_delta_dispatcher", None)
        if dispatcher is not None:
            dispatcher.enqueue(delta)
            return
        await self._on_delta(delta)

    def _sync_bridge_state_to_projector(self, state: MasterState) -> None:
        projector = getattr(self, "projector", None)
        if projector is not None:
            projector.state = state

    async def _on_bridge_contact(self, is_initial: bool, recovered: bool) -> None:
        if self.stop_event.is_set():
            return
        source = getattr(self, "bridge_source", None)
        if source is None or not source.is_fresh():
            return
        was_ready = self._ready
        self._entry_admission_ready = True
        self._ready = True
        self._bridge_stale_notified = False
        await self.settings.set_flag("ready", "true")
        degraded_reason = str(await self.settings.get_flag("degraded_reason") or "")
        if not degraded_reason or degraded_reason.startswith("bridge-"):
            await self.settings.clear_degraded()
        self._publish_system_state_change()
        if not was_ready or is_initial or recovered:
            await self._emit_notification(
                event_key=(
                    f"app:{self._notification_token}:bridge-ready:"
                    f"{safe_fragment(source.epoch, 'init')}:{source.last_seq}"
                ),
                kind="engine.ready",
                severity=NotificationSeverity.INFO,
                text="Движок готов к работе (Signal Bridge активен).",
            )
            log.info(
                "READY signal_bridge epoch=%s seq=%d active_positions=%d",
                source.epoch,
                source.last_seq,
                source.active_position_count(),
            )

    async def _on_bridge_delta(self, delta: MasterDelta) -> None:
        if self.stop_event.is_set():
            return
        dispatcher = getattr(self, "_delta_dispatcher", None)
        if dispatcher is not None:
            dispatcher.enqueue(delta)
            return
        await self._on_delta(delta)

    async def _check_bridge_health(self) -> bool:
        source = getattr(self, "bridge_source", None)
        if source is None:
            return False
        if not source.is_fresh():
            reason = (
                "bridge-awaiting-initial-state" if not source.has_initial_state else "bridge-stale"
            )
            if self._ready or self._entry_admission_ready:
                log.warning("signal bridge stale (%s); switching to close-only", reason)
                await self._set_master_not_ready(reason)
                self._publish_system_state_change()
                if not self._bridge_stale_notified:
                    self._bridge_stale_notified = True
                    await self._emit_notification(
                        event_key=(
                            f"degraded:{reason}:{self._notification_token}:"
                            f"{safe_fragment(source.epoch, 'none')}:{source.last_seq}"
                        ),
                        kind="engine.degraded",
                        severity=NotificationSeverity.WARN,
                        text=(
                            "Signal Bridge не отвечает; новые входы заблокированы "
                            "(режим close-only) до восстановления heartbeat."
                        ),
                    )
            return False
        return True

    async def _bridge_watchdog_loop(self) -> None:
        interval = max(float(getattr(self, "_bridge_watchdog_interval_s", 1.0)), 0.05)
        while not self.stop_event.is_set():
            try:
                await asyncio.wait_for(self.stop_event.wait(), timeout=interval)
                return
            except TimeoutError:
                pass
            try:
                await self._check_bridge_health()
            except Exception as exc:  # noqa: BLE001 - keep watchdog alive
                log.error("signal bridge watchdog error: %s", error_category(exc))

    async def wait_master_deltas(self, timeout_s: float = 10.0) -> None:
        """Wait for all queued and in-flight master deltas to finish executing."""
        dispatcher = getattr(self, "_delta_dispatcher", None)
        if dispatcher is not None:
            await dispatcher.wait_idle(timeout_s=timeout_s)

    async def drain_master_deltas(self) -> None:
        """Drain and fence queued/in-flight master WS delta dispatches (Seam E)."""
        dispatcher = getattr(self, "_delta_dispatcher", None)
        if dispatcher is not None:
            await dispatcher.drain_and_fence()

    async def _on_delta(self, delta) -> None:
        await on_delta(self, delta)

    async def _on_master_critical(self, reason: str) -> None:
        await on_master_critical(self, reason)

    async def _on_stream_reconnect(self) -> None:
        self._stream_reconnect_count += 1
        log.info("master stream transport reconnected - awaiting authoritative boundary")
        await self._set_master_not_ready("stream-reconnecting")

    async def _on_confirmed(self, account_id: str, action, command_key: str | None = None) -> None:
        safe_account = safe_fragment(account_id)
        safe_kind = safe_fragment(getattr(action.kind, "value", action.kind))
        safe_symbol = safe_fragment(getattr(action, "symbol", "symbol"))
        event_key = (
            f"command:{safe_fragment(command_key, 'unknown')}"
            if command_key is not None
            else f"command:unknown:{safe_account}:{safe_kind}:{safe_symbol}"
        )
        formatted_text = format_confirmed_action(action, account_id=account_id)
        await self._emit_notification(
            event_key=event_key,
            kind="execution.confirmed",
            severity=NotificationSeverity.INFO,
            account_id=account_id,
            text=formatted_text,
        )
        try:
            await self.coordinator.on_command_confirmed(account_id, action)
        except Exception:  # noqa: BLE001 - post-fill must not rewrite CONFIRMED
            log.exception(
                "post-fill admission failed for confirmed command (account_id=%s key=%s)",
                safe_account,
                event_key,
            )

    def _sync_shadow_marks(self) -> None:
        exchange = getattr(self, "shadow_exchange", None)
        state = (
            self._master_state()
            if getattr(self, "projector", None) is not None
            or getattr(self, "bridge_source", None) is not None
            else None
        )
        positions = getattr(state, "positions", None) or {}
        if exchange is None or not positions:
            return
        for position in positions.values():
            mark = getattr(position, "mark_price", None)
            if mark is None or mark <= 0:
                continue
            exchange.set_market_price(mark)

    async def _sweep_snapshot_scope(self) -> set[str] | None:
        return await sweep_snapshot_scope(self)

    async def _record_sweep_failures(self, report) -> list[str]:
        return await record_sweep_failures(self, report)

    async def _sweep_hold_reason(self, report) -> str | None:
        return await sweep_hold_reason(self, report)

    async def _periodic_sweep(self) -> None:
        await periodic_sweep(self, default_resnapshot_every=MASTER_RESNAPSHOT_EVERY_SWEEPS)

    # --- Stage 2 public follower/application boundaries -------------------------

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

    def runtime_for_row(self, row) -> FollowerRuntime:
        return runtime_for_row(self, row)

    def new_real_follower_runtime(self, account_id: str) -> FollowerRuntime:
        return new_real_follower_runtime(self, account_id)

    def _runtime_for_row(self, row) -> FollowerRuntime:
        return self.runtime_for_row(row)

    async def register_follower(self, account_id: str) -> FollowerRuntime:
        return await register_follower(self, account_id)

    async def unregister_follower(self, account_id: str) -> FollowerRuntime | None:
        return await unregister_follower(self, account_id)

    async def replace_follower(
        self, account_id: str, replacement: FollowerRuntime | None = None
    ) -> FollowerRuntime:
        return await replace_follower(self, account_id, replacement)

    @asynccontextmanager
    async def follower_lifecycle(self, account_id: str):
        async with follower_lifecycle_cm(self, account_id) as lifecycle:
            yield lifecycle

    @asynccontextmanager
    async def follower_mutation(self, account_id: str):
        async with self.follower_lifecycle(account_id) as lifecycle:
            yield lifecycle.runtime

    async def pause_entries(self, timeout_s: float = 5.0) -> None:
        await self.coordinator.pause_barrier(timeout_s=timeout_s)

    async def resume_entries(self) -> None:
        await self.coordinator.resume_after_pause()

    async def reopen_entries_while_paused(self) -> None:
        if await self.settings.get_flag("allow_new_entries") != "false":
            raise RuntimeError("cannot reopen paused admission while entries are enabled")
        await self.coordinator.open_generation_admission()

    async def snapshot_follower(self, account_id: str):
        runtime = self.follower_registry.get(account_id)
        if runtime is None:
            raise KeyError(f"follower runtime {account_id!r} not found")
        return await self.coordinator.snapshot_follower(runtime)

    async def reconcile_follower(self, account_id: str, reason: str = "application"):
        if self.follower_registry.get(account_id) is None:
            raise KeyError(f"follower runtime {account_id!r} not found")
        if self._is_signal_bridge_mode() and (
            self.bridge_source is None or not self.bridge_source.has_initial_state
        ):
            return ReconcileReport(per_account={account_id: 0}, authoritative=False)
        return await self.reconciler.reconcile(
            self._master_state().snapshot_copy(),
            account_ids=[account_id],
            reason=reason,
        )

    async def reconcile_all(self, reason: str = "application"):
        if self._is_signal_bridge_mode() and (
            self.bridge_source is None or not self.bridge_source.has_initial_state
        ):
            return ReconcileReport(
                per_account={fr.account_id: 0 for fr in self.follower_registry.snapshot()},
                authoritative=False,
            )
        return await self.reconciler.reconcile(
            self._master_state().snapshot_copy(),
            reason=reason,
        )

    def metrics_snapshot(self) -> dict:
        metrics = getattr(self, "metrics", None)
        if metrics is None:
            return {}
        queue = getattr(self, "_ingest_queue", None)
        pending = getattr(self, "_pending_generations", None)
        if queue is not None:
            with contextlib.suppress(Exception):
                metrics.set_ingest(
                    queue.qsize(),
                    len(pending) if pending is not None else 0,
                    getattr(self, "_ingest_dropped", 0),
                )
        postfill = getattr(getattr(self, "coordinator", None), "_postfill_tasks", None)
        with contextlib.suppress(Exception):
            metrics.set_postfill_pending(len(postfill) if postfill is not None else 0)
        return metrics.snapshot()


def now_ms() -> int:
    return int(time.time() * 1000)


async def AccountRepo_all(db: Database):
    return await db.fetchall("SELECT * FROM accounts ORDER BY id")


__all__ = [
    "AccountRepo_all",
    "App",
    "BOOT_CONCURRENCY",
    "CLOCK_DRIFT_MAX_MS",
    "DeltaDispatcher",
    "FollowerLifecycle",
    "HTTP_MAX_CONNECTIONS",
    "HTTP_MAX_KEEPALIVE_CONNECTIONS",
    "INGEST_QUEUE_MAX",
    "MASTER_BOUNDARY_MAX_PASSES",
    "MASTER_INGEST_MAX_AGE_S",
    "MASTER_RESNAPSHOT_EVERY_SWEEPS",
    "MasterIngestEnvelope",
    "STOP_STEP_TIMEOUT_S",
    "STOP_TOTAL_TIMEOUT_S",
    "STREAM_READY_TIMEOUT_S",
    "TESTNET_REST_URL",
    "TESTNET_WS_URL",
    "now_ms",
    "validate_shadow_boot",
]
