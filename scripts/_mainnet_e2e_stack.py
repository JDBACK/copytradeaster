"""Mainnet E2E runtime context, S0 bootstrap/GTX proof, and Stage2Process stack boot."""

from __future__ import annotations

import time
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from decimal import Decimal as D
from typing import Any
from unittest.mock import AsyncMock

import httpx
from _mainnet_e2e_flatten import compute_total_equity_usdt, verify_all_flat_mainnet
from _mainnet_e2e_guards import (
    E2E_DB_PATH,
    E2E_LOG_PATH,
    FOLLOWER_ID,
    HARD_MAX_LOSS_USDT,
    MAINNET_REGISTRATION_CHAIN_ID,
    MAINNET_REST_URL,
    MAINNET_TRADING_CHAIN_ID,
    MAINNET_WS_URL,
    WATCHED_SYMBOLS,
    LossCircuitBreaker,
    MainnetAgentCreds,
    enforce_qty_cap,
)

from copytradeaster.app import App
from copytradeaster.application.adapters import build_stage2_composition
from copytradeaster.application.engine import Stage2Process
from copytradeaster.aster.trading_api import AsterClient
from copytradeaster.config import Settings
from copytradeaster.storage.database import Database


@dataclass
class MainnetRunContext:
    results: dict[str, Any]
    creds: MainnetAgentCreds
    enc_key_hex: str
    bridge_token: str
    pub_http: httpx.AsyncClient
    audit_http: httpx.AsyncClient
    MarginMode: Any
    PositionData: Any
    PositionSnapshot: Any
    ScreenState: Any
    PentagonSide: Any
    SignalBridgePublisher: Any
    select_bridge_positions: Any
    PositionTracker: Any
    breaker: LossCircuitBreaker | None = None
    orders_authorized_and_started: bool = False
    process: Stage2Process | None = None
    app: Any = None
    runtime: Any = None
    service: Any = None
    audit: AsterClient | None = None
    publisher: Any = None
    tracker: Any = None
    active_tracker_ref: list[Any] = field(default_factory=list)
    filters_map: dict[str, Any] = field(default_factory=dict)
    latencies_ms: list[float] = field(default_factory=list)
    small_btc_slippage_bps: list[str] = field(default_factory=list)
    tier2_btc_slippage_bps: list[str] = field(default_factory=list)
    snap_clock: datetime = field(default_factory=lambda: datetime.now(UTC))

    def next_ts(self) -> datetime:
        self.snap_clock = self.snap_clock + timedelta(seconds=2)
        return self.snap_clock

    async def check_equity(self, client: AsterClient, stage: str) -> D:
        assert self.breaker is not None
        eq, wallet = await compute_total_equity_usdt(client, FOLLOWER_ID)
        cp = self.breaker.evaluate(stage=stage, current_equity_usdt=eq, wallet_balance_usdt=wallet)
        print(
            f"[EQUITY {stage}] equity={cp.equity_usdt} wallet={cp.wallet_balance_usdt} "
            f"loss={cp.loss_usdt}/{HARD_MAX_LOSS_USDT} USDT"
        )
        return eq

    async def push_confirmed(
        self,
        positions: list,
        *,
        screen_state=None,
        position_count: int | None = None,
        assets_value_usdt: float = 2500.0,
        stream_is_live: bool = True,
        frames: int = 2,
        tracker_obj: Any = None,
    ) -> tuple[list, float]:
        assert self.app is not None and self.audit is not None and self.publisher is not None
        st = self.ScreenState.HAS_POSITIONS if screen_state is None else screen_state
        tr = self.tracker if tracker_obj is None else tracker_obj
        t0 = time.perf_counter()
        all_events, last_snap = [], None
        for _ in range(frames):
            snap = self.PositionSnapshot(
                captured_at=self.next_ts(),
                screen_state=st,
                position_count=len(positions) if position_count is None else position_count,
                assets_value_usdt=assets_value_usdt,
                positions=list(positions),
            )
            all_events.extend(tr.process_snapshot(snap))
            last_snap = snap
        assert last_snap is not None
        is_scrolled, pos_count, wire_positions = self.select_bridge_positions(
            last_snap, tr.positions_list()
        )
        self.publisher.publish_state(
            captured_at=last_snap.captured_at,
            stream_is_live=stream_is_live,
            is_scrolled=is_scrolled,
            position_count=pos_count,
            assets_value_usdt=tr.last_assets_value,
            positions=wire_positions,
            events=all_events,
            active_positions=len(tr.active_positions),
        )
        assert await self.publisher.wait_until_idle(timeout=15.0)
        await self.app.wait_master_deltas(timeout_s=60.0)
        await self.app.executor.wait_until_idle(FOLLOWER_ID)
        elapsed_ms = round((time.perf_counter() - t0) * 1000.0, 1)
        self.latencies_ms.append(elapsed_ms)
        for pos in await self.audit.position_risk(FOLLOWER_ID):
            if pos.position_amt != 0:
                enforce_qty_cap(pos.symbol, pos.position_amt)
        return all_events, elapsed_ms

    def build_scaled_leader_pos(
        self,
        symbol: str,
        side,
        *,
        target_follower_qty: D,
        step: D,
        leverage: int,
        entry_price: D,
        mark_price: D | None = None,
        extra_margin_follower_usdt: D = D("0"),
        sl_price: D | None = None,
        tp_price: D | None = None,
        scale_factor: D = D("100"),
    ):
        enforce_qty_cap(symbol, target_follower_qty)
        mp = entry_price if mark_price is None else mark_price
        leader_qty = (target_follower_qty + step * D("0.35")) * scale_factor
        leader_base = leader_qty * entry_price / D(leverage)
        extra_leader = (
            extra_margin_follower_usdt * (leader_qty / target_follower_qty)
            if target_follower_qty > 0
            else D("0")
        )
        leader_margin = (leader_base + extra_leader).quantize(D("0.01"))
        return self.PositionData(
            symbol=symbol,
            side=side,
            margin_mode=self.MarginMode.ISOLATED,
            leverage=leverage,
            size=float(leader_qty),
            size_asset=symbol.removesuffix("USDT"),
            margin_usdt=float(leader_margin),
            avg_entry_price=float(entry_price),
            mark_price=float(mp),
            pnl_usdt=0.0,
            tp_price=float(tp_price) if tp_price is not None else None,
            sl_price=float(sl_price) if sl_price is not None else None,
        )

    async def latest_exchange_order(self, symbol: str, kind: str) -> Any | None:
        assert self.app is not None and self.audit is not None
        row = await self.app.db.fetchone(
            "SELECT client_order_id FROM execution_commands "
            "WHERE account_id=? AND kind=? AND status='CONFIRMED' "
            "AND payload LIKE ? ORDER BY rowid DESC LIMIT 1",
            (FOLLOWER_ID, kind, f'%"{symbol}"%'),
        )
        if row is None or not row["client_order_id"]:
            return None
        return await self.audit.query_order(
            FOLLOWER_ID, symbol, orig_client_order_id=str(row["client_order_id"])
        )


async def boot_bridge_stack(ctx: MainnetRunContext, agent_ip_tokens: list[str]) -> None:
    cfg = Settings(
        _env_file=None,
        encryption_key=ctx.enc_key_hex,
        rest_base_url=MAINNET_REST_URL,
        ws_user_base=MAINNET_WS_URL,
        trading_chain_id=MAINNET_TRADING_CHAIN_ID,
        registration_chain_id=MAINNET_REGISTRATION_CHAIN_ID,
        allow_mainnet=True,
        dry_run=False,
        builder_address="",
        db_path=E2E_DB_PATH,
        log_path=E2E_LOG_PATH,
        position_mode="HEDGE",
        master_source="signal_bridge",
        sizing_mode="deposit_share",
        allow_naked_positions=True,
        allow_dynamic_symbols=True,
        symbol_whitelist=["BTCUSDT"],
        deposit_share_margin_cap=D("0.95"),
        margin_sync_min_delta_usdt=D("1.0"),
        bridge_enabled=True,
        bridge_bind_host="127.0.0.1",
        bridge_port=8099,
        bridge_token=ctx.bridge_token,
        bridge_stale_seconds=4,
        reentry_prompt_enabled=True,
        telegram_notifications_enabled=True,
        miniapp_enabled=False,
        reconcile_interval_s=3600,
        require_agent_ip_whitelist=bool(agent_ip_tokens),
        aster_egress_ips=agent_ip_tokens,
    )
    assert cfg.is_mainnet is True and cfg.allow_mainnet is True and cfg.dry_run is False

    holder: dict[str, Any] = {}

    def _app_factory(settings: Settings, db: Database, notifier) -> App:
        return App(settings, db=db, notifier=notifier, bridge_port=0)

    def _application_factory(app_obj: App):
        comp = build_stage2_composition(app_obj, admin_ids=[])
        holder["composition"] = comp
        return comp.application

    class _DummyTelegram:
        bot = object()

        async def run(self, stop_event, *, close_session: bool = False) -> None:
            del close_session
            stop_event.set()

        async def shutdown(self, *, close_session: bool = False) -> None:
            del close_session

        async def close_session(self) -> None:
            pass

    class _DummyWorker:
        async def start(self) -> None:
            pass

        async def stop(self, *, drain: bool = False, timeout: float | None = None) -> None:
            del drain, timeout

    process = Stage2Process(
        cfg,
        app_factory=_app_factory,
        application_factory=_application_factory,
        telegram_factory=lambda _cfg, _app: _DummyTelegram(),
        worker_factory=lambda _bot, _db, _cfg: _DummyWorker(),
        history_factory=lambda _app: AsyncMock(),
        enable_user_event_delivery=True,
    )
    await process.start()

    app = process.app
    assert app is not None
    assert app.bridge_server is not None and app.bridge_server.is_running
    assert app.bridge_source is not None
    # Prove ephemeral localhost port does NOT collide with live Testnet bot port 8091.
    assert ":8091" not in app.bridge_server.base_url
    comp = holder["composition"]
    runtime = comp.runtime
    service = comp.application
    audit = AsterClient(
        ctx.audit_http,
        MAINNET_REST_URL,
        app.limiter,
        app.credentials,
        app.credentials,
        app.nonces,
        dry_run=False,
    )

    # Pre-initial-state guard
    assert app.ready is False
    assert app.bridge_source.has_initial_state is False
    await runtime.reconcile_all()
    await verify_all_flat_mainnet(
        audit, FOLLOWER_ID, watched_symbols=WATCHED_SYMBOLS, verification_rounds=1, sleep_s=0.0
    )

    filters_map = app._filters()
    for sym in ("BTCUSDT", "ETHUSDT", "CLUSDT", "BZUSDT"):
        assert sym in filters_map

    tracker = ctx.PositionTracker(confirm_frames=2)
    ctx.active_tracker_ref = [tracker]
    publisher = ctx.SignalBridgePublisher(
        base_url=app.bridge_server.base_url,
        token=ctx.bridge_token,
        heartbeat_seconds=1.5,
        timeout_seconds=10.0,
        state_provider=lambda: (True, len(ctx.active_tracker_ref[0].active_positions)),
    )
    await publisher.start()

    ctx.process, ctx.app, ctx.runtime = process, app, runtime
    ctx.service, ctx.audit, ctx.filters_map = service, audit, filters_map
    ctx.tracker, ctx.publisher = tracker, publisher
