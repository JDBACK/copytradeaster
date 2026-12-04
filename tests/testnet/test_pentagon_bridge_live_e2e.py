"""Full cross-repo LIVE AsterDex Testnet E2E suite for PentagonStream Signal Bridge.

Wires REAL ``pentagonstream`` (``PositionTracker(confirm_frames=2)`` +
``SignalBridgePublisher``) -> REAL authenticated HTTP (``Authorization: Bearer``)
-> REAL ``copytradeaster`` (``Stage2Process`` + ``App(master_source="signal_bridge")``
+ ``SignalBridgeServer`` + ``NotificationRouter`` + ``UserApplicationService`` +
REAL ``AsterClient``) against ``https://fapi.asterdex-testnet.com`` ONLY
(``CT_ALLOW_MAINNET=false`` strictly enforced).

Covers all 8 live acceptance scenarios end-to-end with independent signed REST
audits and unconditional all-symbol flatten + flat audit in ``finally``:
- S1: 1:1 Deposit Share open WITHOUT stop-loss (BTCUSDT:LONG, ISOLATED, Hedge Mode)
      + zero SAFETY_NAKED closes across full reconcile sweep.
- S2: Live TP + SL attach and replace-before-cancel (0 duplicates, 0 steady-state cmds).
- S3: Live scale-in + isolated margin top-up (POST /fapi/v3/positionMargin increasing
      real isolatedWallet + uPnL-immune 0-command steady sweep) + partial close (~50%).
- S4: Live Hedge Mode simultaneous BTCUSDT LONG + SHORT AND dynamic non-whitelisted
      commodity symbol (CLUSDT) with lazy leverageBracket + real venue leverage clamping.
- S5: Live scrolled-viewport freeze (is_scrolled=True omits BTCUSDT:LONG & CLUSDT:LONG
      -> unseen legs stay OPEN while visible ETHUSDT:LONG OPENS).
- S6: Live manual External Close latch (direct raw AsterClient close of ETHUSDT:LONG ->
      leader scale-in keeps follower FLAT with ZERO Re-Entry Prompt).
- S7: Live own-SL External Close -> durable Telegram Re-Entry Prompt (2-button inline
      keyboard, auto re-entry OFF) -> UserApplicationService.confirm_reentry ->
      immediate live re-entry on Testnet.
- S8: Live stale-heartbeat close-only guard -> recovery -> real 54h Boost snapshot
      slice replay (PositionTracker confirm_frames=2) -> 100% flat clean close + audit.
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import os
import sqlite3
import sys
import time
from datetime import UTC, datetime, timedelta
from decimal import ROUND_DOWN, ROUND_HALF_UP
from decimal import Decimal as D
from pathlib import Path
from typing import Any
from unittest.mock import AsyncMock

import httpx
import pytest

from copytradeaster.app import App
from copytradeaster.application.adapters import build_stage2_composition
from copytradeaster.application.engine import Stage2Process
from copytradeaster.aster.rate_limits import RateLimits
from copytradeaster.aster.trading_api import AsterClient, PlaceOrderRequest
from copytradeaster.bridge import HEALTH_PATH
from copytradeaster.config import Settings
from copytradeaster.credentials.service import SqliteCredentials
from copytradeaster.domain.models import (
    PosSide,
    RiskPolicy,
    Side,
    normalize_margin_type,
)
from copytradeaster.notifications.worker import reentry_keyboard
from copytradeaster.risk.engine import floor_to_step
from copytradeaster.storage.database import Database
from copytradeaster.storage.repositories import (
    NonceStore,
    SettingsRepo,
    TelegramUserRepo,
)
from tests.testnet.support.builder_live import ensure_testnet_guard

pytestmark = [
    pytest.mark.testnet,
    pytest.mark.skipif(
        os.environ.get("CT_TESTNET") != "1",
        reason="signed testnet runs require CT_TESTNET=1",
    ),
]

TESTNET_REST_URL = "https://fapi.asterdex-testnet.com"
TESTNET_WS_URL = "wss://fstream.asterdex-testnet.com/ws"
CACHE_FOLLOWER_DB = Path("data/pentagon-bridge-e2e.sqlite3")
FOLLOWER_ID = "pbe-f01"
OWNER_TG_ID = 777001
BRIDGE_TOKEN = "live-testnet-e2e-bridge-token-v1"
PENTAGON_SRC = Path("/home/jd_ebash/pentagonstram/src")
SNAPSHOTS_54H_PATH = Path(
    "/home/jd_ebash/pentagonstram/captures/full_boost_backtest/all_snapshots.json"
)
_SEED_TABLES = ("accounts", "credentials", "copy_settings", "agent_validations", "telegram_users")


def _import_pentagonstream():
    """Import real pentagonstream modules cleanly without modifying that repo."""
    if not PENTAGON_SRC.exists():
        pytest.skip(f"pentagonstream src not found at {PENTAGON_SRC}")
    src_str = str(PENTAGON_SRC)
    if src_str not in sys.path:
        sys.path.insert(0, src_str)
    from pentagonstream.models import (
        MarginMode,
        PositionData,
        PositionSnapshot,
        ScreenState,
    )
    from pentagonstream.models import (
        Side as PentagonSide,
    )
    from pentagonstream.signal_bridge import SignalBridgePublisher, select_bridge_positions
    from pentagonstream.state import PositionTracker

    return (
        MarginMode,
        PositionData,
        PositionSnapshot,
        ScreenState,
        PentagonSide,
        SignalBridgePublisher,
        select_bridge_positions,
        PositionTracker,
    )


def _round_tick(price: D, tick: D, *, down: bool = False) -> D:
    if tick <= 0:
        return price
    rounding = ROUND_DOWN if down else ROUND_HALF_UP
    return (price / tick).to_integral_value(rounding=rounding) * tick


def _copy_table(src: sqlite3.Connection, dst: sqlite3.Connection, table: str) -> int:
    src_tables = {
        row[0] for row in src.execute("SELECT name FROM sqlite_master WHERE type='table'")
    }
    dst_tables = {
        row[0] for row in dst.execute("SELECT name FROM sqlite_master WHERE type='table'")
    }
    if table not in src_tables or table not in dst_tables:
        return 0
    src_cols = [row[1] for row in src.execute(f"PRAGMA table_info({table})")]
    dst_cols = [row[1] for row in dst.execute(f"PRAGMA table_info({table})")]
    cols = [col for col in src_cols if col in dst_cols]
    if not cols:
        return 0
    names = ", ".join(f'"{col}"' for col in cols)
    placeholders = ", ".join("?" for _ in cols)
    rows = src.execute(f"SELECT {names} FROM {table}").fetchall()
    if rows:
        dst.executemany(f'INSERT OR REPLACE INTO "{table}" ({names}) VALUES ({placeholders})', rows)
        dst.commit()
    return len(rows)


async def _ensure_provisioned_follower_db(base_cfg: Settings) -> tuple[Path, str]:
    """Ensure CACHE_FOLLOWER_DB holds a funded REAL Testnet follower (0600, zero plaintext keys)."""
    ensure_testnet_guard(
        base_cfg.rest_base_url,
        base_cfg.trading_chain_id,
        base_cfg.registration_chain_id,
    )
    assert not base_cfg.allow_mainnet, "REFUSED: CT_ALLOW_MAINNET must remain false"

    need_provision = not CACHE_FOLLOWER_DB.exists()
    if not need_provision:
        try:
            conn = sqlite3.connect(f"file:{CACHE_FOLLOWER_DB}?mode=ro", uri=True)
            row = conn.execute("SELECT id FROM accounts WHERE id = ?", (FOLLOWER_ID,)).fetchone()
            conn.close()
            if row is None:
                need_provision = True
        except sqlite3.Error:
            need_provision = True

    if not need_provision:
        # Check live USDT balance via signed read (read-only check on temp copy)
        tmp_db = Database(CACHE_FOLLOWER_DB)
        await tmp_db.connect()
        try:
            creds = SqliteCredentials(tmp_db, base_cfg.encryption_key_bytes(), trading_chain_id=714)
            await creds.load()
            nonces = NonceStore(tmp_db)
            limiter = RateLimits(2400, 1200, 300)
            async with httpx.AsyncClient(timeout=15.0) as http:
                client = AsterClient(
                    http, base_cfg.rest_base_url, limiter, creds, creds, nonces, dry_run=False
                )
                bals = await client.balance(FOLLOWER_ID)
                usdt = next((b.balance for b in bals if b.asset == "USDT"), D(0))
                if usdt < D("100"):
                    need_provision = True
        except Exception:
            need_provision = True
        finally:
            await tmp_db.close()

    if need_provision:
        import importlib.util

        spec = importlib.util.spec_from_file_location(
            "provision_scale_testnet",
            Path(__file__).parents[2] / "scripts" / "provision_scale_testnet.py",
        )
        assert spec is not None and spec.loader is not None
        prov = importlib.util.module_from_spec(spec)
        sys.modules[spec.name] = prov
        spec.loader.exec_module(prov)
        args = prov._parser().parse_args(
            [
                "--db",
                str(CACHE_FOLLOWER_DB),
                "--count",
                "1",
                "--prefix",
                "pbe-f",
                "--position-mode",
                "hedge",
                "--bind-telegram-user",
                str(OWNER_TG_ID),
            ]
        )
        last_err = ""
        for attempt in range(1, 4):
            summary = await prov.run(args)
            if int(summary.get("error_count", 1)) == 0:
                break
            last_err = str(summary.get("errors"))
            await asyncio.sleep(2.0 * attempt)
        else:
            pytest.fail(f"failed to provision live Testnet follower after retries: {last_err}")
        os.chmod(CACHE_FOLLOWER_DB, 0o600)

    return CACHE_FOLLOWER_DB, FOLLOWER_ID


async def _prepare_scratch_db(
    tmp_path: Path, base_cfg: Settings, src_db: Path, account_id: str
) -> Path:
    """Clone the provisioned follower read-only into an isolated 0600 tmp_path SQLite DB."""
    scratch_db = tmp_path / "pentagon_bridge_live_e2e.sqlite3"
    db = Database(scratch_db)
    await db.connect()
    try:
        await db.migrate()
    finally:
        await db.close()

    src = sqlite3.connect(f"file:{src_db}?mode=ro", uri=True)
    dst = sqlite3.connect(scratch_db)
    try:
        for table in _SEED_TABLES:
            _copy_table(src, dst, table)
        # Keep ONLY our dedicated follower (no master wallet!) and mark direct mode.
        dst.execute("DELETE FROM accounts WHERE id != ?", (account_id,))
        dst.execute(
            "UPDATE accounts SET enabled = 1, identity_source = 'direct', "
            "builder_address = NULL, builder_name = NULL, builder_max_fee_rate = NULL "
            "WHERE id = ?",
            (account_id,),
        )
        dst.commit()
    finally:
        dst.close()
        src.close()

    # Ensure active permissive policy + linked enabled Telegram owner row.
    db2 = Database(scratch_db)
    await db2.connect()
    try:
        await SettingsRepo(db2).upsert_policy(
            RiskPolicy(
                risk_percent=D("0.01"),
                max_leverage=50,
                max_entry_deviation_pct=D("0.10"),
                enabled=True,
                allow_new_entries=True,
            ),
            account_id,
        )
        await TelegramUserRepo(db2).upsert(
            OWNER_TG_ID,
            OWNER_TG_ID,
            role="USER",
            account_id=account_id,
            notifications_enabled=True,
            access_enabled=True,
        )
    finally:
        await db2.close()
    os.chmod(scratch_db, 0o600)
    return scratch_db


async def _fetch_live_mark(http: httpx.AsyncClient, symbol: str) -> D:
    resp = await http.get(f"{TESTNET_REST_URL}/fapi/v3/premiumIndex", params={"symbol": symbol})
    resp.raise_for_status()
    return D(str(resp.json()["markPrice"]))


async def _flatten_all_symbols(client: AsterClient, account_id: str) -> None:
    """Cancel ALL open orders and close ALL non-zero positions across every symbol."""
    for attempt in range(8):
        try:
            open_orders = await client.open_orders(account_id)
            for order in open_orders:
                with contextlib.suppress(Exception):
                    await client.cancel_order(
                        account_id,
                        order.symbol,
                        orig_client_order_id=order.client_order_id,
                    )
            positions = await client.position_risk(account_id)
            nonzero = [p for p in positions if p.position_amt != 0]
            for pos in nonzero:
                side = Side.SELL if pos.position_amt > 0 else Side.BUY
                with contextlib.suppress(Exception):
                    await client.place_order(
                        account_id,
                        PlaceOrderRequest(
                            symbol=pos.symbol,
                            side=side,
                            type="MARKET",
                            quantity=abs(pos.position_amt),
                            reduce_only=pos.position_side == PosSide.BOTH,
                            position_side=pos.position_side,
                            new_client_order_id=f"pbe-flat-{attempt}-{time.time_ns()}"[:36],
                            new_order_resp_type="RESULT",
                        ),
                    )
            await asyncio.sleep(1.0)
            rem_pos = [p for p in await client.position_risk(account_id) if p.position_amt != 0]
            rem_oo = await client.open_orders(account_id)
            if not rem_pos and not rem_oo:
                return
        except Exception:
            if attempt == 7:
                raise
        await asyncio.sleep(0.8 * (attempt + 1))
    raise AssertionError(f"{account_id} failed to flatten across all symbols")


async def _assert_all_flat(client: AsterClient, account_id: str) -> None:
    positions = await client.position_risk(account_id)
    nonzero = [
        (p.symbol, p.position_side.value, str(p.position_amt))
        for p in positions
        if p.position_amt != 0
    ]
    assert not nonzero, f"{account_id} NOT FLAT: {nonzero}"
    orders = await client.open_orders(account_id)
    assert not orders, (
        f"{account_id} has leftover open orders: "
        f"{[(o.symbol, o.position_side.value, o.type, o.order_id) for o in orders]}"
    )


async def _find_pos(client: AsterClient, account_id: str, symbol: str, side: PosSide):
    for p in await client.position_risk(account_id, symbol):
        if p.symbol == symbol and p.position_side == side and p.position_amt != 0:
            return p
    return None


async def _leg_orders(
    client: AsterClient, account_id: str, symbol: str, side: PosSide, order_type: str
) -> list:
    return [
        o
        for o in await client.open_orders(account_id, symbol)
        if o.position_side == side and o.type == order_type and o.client_order_id.startswith("ct")
    ]


async def test_pentagon_signal_bridge_full_live_e2e(tmp_path: Path) -> None:
    """Full online live AsterDex Testnet E2E campaign across Scenarios 1–8."""
    (
        MarginMode,
        PositionData,
        PositionSnapshot,
        ScreenState,
        PentagonSide,
        SignalBridgePublisher,
        select_bridge_positions,
        PositionTracker,
    ) = _import_pentagonstream()

    env_cfg = Settings()
    ensure_testnet_guard(
        env_cfg.rest_base_url,
        env_cfg.trading_chain_id,
        env_cfg.registration_chain_id,
    )
    assert env_cfg.allow_mainnet is False, "CT_ALLOW_MAINNET must be false"

    src_db, fid = await _ensure_provisioned_follower_db(env_cfg)
    scratch_db = await _prepare_scratch_db(tmp_path, env_cfg, src_db, fid)

    cfg = Settings(
        _env_file=None,
        encryption_key=env_cfg.encryption_key,
        rest_base_url=TESTNET_REST_URL,
        ws_user_base=TESTNET_WS_URL,
        trading_chain_id=714,
        registration_chain_id=56,
        allow_mainnet=False,
        dry_run=False,
        builder_address="",
        db_path=scratch_db,
        log_path=tmp_path / "logs" / "pentagon_e2e.log",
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
        bridge_port=8091,
        bridge_token=BRIDGE_TOKEN,
        bridge_stale_seconds=4,
        reentry_prompt_enabled=True,
        telegram_notifications_enabled=True,
        miniapp_enabled=False,
        reconcile_interval_s=3600,
    )
    ensure_testnet_guard(cfg.rest_base_url, cfg.trading_chain_id, cfg.registration_chain_id)
    assert cfg.allow_mainnet is False and cfg.is_testnet is True and cfg.dry_run is False

    # Independent signed audit client (separate httpx client, shares NonceStore via DB).
    audit_http = httpx.AsyncClient(timeout=httpx.Timeout(20.0))
    pub_http = httpx.AsyncClient(timeout=httpx.Timeout(10.0))

    # Pre-flight normalize single-asset USDT + HEDGE + 100% flat before starting Stage2Process.
    pre_db = Database(scratch_db)
    await pre_db.connect()
    try:
        pre_creds = SqliteCredentials(pre_db, cfg.encryption_key_bytes(), trading_chain_id=714)
        await pre_creds.load()
        pre_client = AsterClient(
            audit_http,
            cfg.rest_base_url,
            RateLimits(2400, 1200, 300),
            pre_creds,
            pre_creds,
            NonceStore(pre_db),
            dry_run=False,
        )
        await _flatten_all_symbols(pre_client, fid)
        if await pre_client.get_multi_assets_mode(fid):
            await pre_client.set_multi_assets_mode(fid, False)
        assert await pre_client.get_multi_assets_mode(fid) is False
        if not await pre_client.get_position_mode(fid):
            await pre_client.set_position_mode(fid, True)
        assert await pre_client.get_position_mode(fid) is True
        await _assert_all_flat(pre_client, fid)
        bals = await pre_client.balance(fid)
        usdt_start = next((b.balance for b in bals if b.asset == "USDT"), D(0))
        assert usdt_start >= D("100"), f"follower {fid} USDT too low: {usdt_start}"
        print(f"\n[PREFLIGHT] {fid}: USDT={usdt_start} HEDGE=True multiAssets=False FLAT-ALL")
    finally:
        await pre_db.close()

    holder: dict[str, Any] = {}

    def _app_factory(settings: Settings, db: Database, notifier) -> App:
        return App(settings, db=db, notifier=notifier, bridge_port=0)

    def _application_factory(app: App):
        comp = build_stage2_composition(app, admin_ids=[])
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

    publisher = None
    audit: AsterClient | None = None
    evidence: dict[str, Any] = {}

    await process.start()
    try:
        app = process.app
        assert app is not None
        assert app.bridge_server is not None and app.bridge_server.is_running
        assert app.bridge_source is not None
        comp = holder["composition"]
        runtime = comp.runtime
        service = comp.application
        audit = AsterClient(
            audit_http,
            cfg.rest_base_url,
            app.limiter,
            app.credentials,
            app.credentials,
            app.nonces,
            dry_run=False,
        )

        # Pre-initial-state guard on live App + Stage2RuntimeAdapter.
        assert app.ready is False
        assert app.bridge_source.has_initial_state is False
        await runtime.reconcile_all()
        await _assert_all_flat(audit, fid)

        filters_map = app._filters()
        btc_flt = filters_map["BTCUSDT"]
        eth_flt = filters_map["ETHUSDT"]
        cl_flt = filters_map["CLUSDT"]

        tracker = PositionTracker(confirm_frames=2)
        publisher = SignalBridgePublisher(
            base_url=app.bridge_server.base_url,
            token=BRIDGE_TOKEN,
            heartbeat_seconds=1.5,
            timeout_seconds=10.0,
            state_provider=lambda: (True, len(tracker.active_positions)),
        )
        await publisher.start()

        snap_clock = datetime.now(UTC)

        def _next_ts() -> datetime:
            nonlocal snap_clock
            snap_clock = snap_clock + timedelta(seconds=2)
            return snap_clock

        async def push_confirmed(
            positions: list,
            *,
            screen_state=ScreenState.HAS_POSITIONS,
            position_count: int | None = None,
            assets_value_usdt: float = 10000.0,
            stream_is_live: bool = True,
            frames: int = 2,
        ) -> list:
            """Feed 2 frames into real PositionTracker(confirm_frames=2) and publish over HTTP."""
            all_events = []
            last_snap = None
            for _ in range(frames):
                snap = PositionSnapshot(
                    captured_at=_next_ts(),
                    screen_state=screen_state,
                    position_count=len(positions) if position_count is None else position_count,
                    assets_value_usdt=assets_value_usdt,
                    positions=list(positions),
                )
                all_events.extend(tracker.process_snapshot(snap))
                last_snap = snap
            assert last_snap is not None
            is_scrolled, pos_count, wire_positions = select_bridge_positions(
                last_snap, tracker.positions_list()
            )
            publisher.publish_state(
                captured_at=last_snap.captured_at,
                stream_is_live=stream_is_live,
                is_scrolled=is_scrolled,
                position_count=pos_count,
                assets_value_usdt=tracker.last_assets_value,
                positions=wire_positions,
                events=all_events,
                active_positions=len(tracker.active_positions),
            )
            assert await publisher.wait_until_idle(timeout=15.0)
            await app.wait_master_deltas(timeout_s=60.0)
            await app.executor.wait_until_idle(fid)
            return all_events

        def make_pos(
            symbol: str,
            side,
            *,
            leverage: int,
            margin_usdt: float,
            entry_price: float,
            mark_price: float | None = None,
            size: float | None = None,
            sl_price: float | None = None,
            tp_price: float | None = None,
        ):
            mp = mark_price if mark_price is not None else entry_price
            qty = (
                size
                if size is not None
                else round((margin_usdt * leverage) / max(entry_price, 1e-6), 6)
            )
            return PositionData(
                symbol=symbol,
                side=side,
                margin_mode=MarginMode.ISOLATED,
                leverage=leverage,
                size=qty,
                size_asset=symbol.removesuffix("USDT"),
                margin_usdt=margin_usdt,
                avg_entry_price=entry_price,
                mark_price=mp,
                pnl_usdt=0.0,
                tp_price=tp_price,
                sl_price=sl_price,
            )

        # =====================================================================
        # SCENARIO 1: 1:1 Deposit Share Open WITHOUT Stop-Loss (BTCUSDT:LONG)
        # =====================================================================
        btc_mark = await _fetch_live_mark(pub_http, "BTCUSDT")
        bal_s1 = await audit.balance(fid)
        equity_s1 = next(b.balance for b in bal_s1 if b.asset == "USDT")
        expected_s1_qty = floor_to_step(
            equity_s1 * D("0.05") * D(20) / btc_mark,
            btc_flt.step_size,
        )
        assert expected_s1_qty >= btc_flt.min_qty

        btc_long_s1 = make_pos(
            "BTCUSDT",
            PentagonSide.LONG,
            leverage=20,
            margin_usdt=500.0,  # 500 / 10000 = 0.05 deposit_share
            entry_price=float(btc_mark),
            mark_price=float(btc_mark),
            sl_price=None,
            tp_price=None,
        )
        await push_confirmed([btc_long_s1])

        assert app.ready is True
        assert app._master_entry_admitted() is True
        pos_s1 = await _find_pos(audit, fid, "BTCUSDT", PosSide.LONG)
        assert pos_s1 is not None, "S1: BTCUSDT:LONG failed to open on live Testnet"
        assert pos_s1.position_amt == expected_s1_qty, (
            f"S1 qty mismatch: actual={pos_s1.position_amt} expected={expected_s1_qty} "
            f"(equity={equity_s1}, mark={btc_mark})"
        )
        assert normalize_margin_type(pos_s1.margin_type) == "ISOLATED"
        assert pos_s1.leverage == 20
        assert await _leg_orders(audit, fid, "BTCUSDT", PosSide.LONG, "STOP_MARKET") == []
        assert await _leg_orders(audit, fid, "BTCUSDT", PosSide.LONG, "TAKE_PROFIT_MARKET") == []

        # Full reconcile sweep must NOT SAFETY_NAKED close and must emit 0 commands!
        rep_s1 = await app.reconcile_all(reason="s1-naked-verify")
        assert rep_s1.per_account == {fid: 0}, f"S1 steady sweep emitted commands: {rep_s1}"
        pos_s1_after = await _find_pos(audit, fid, "BTCUSDT", PosSide.LONG)
        assert pos_s1_after is not None and pos_s1_after.position_amt == expected_s1_qty

        async def latest_exchange_oid(symbol: str, kind: str) -> int | None:
            row = await app.db.fetchone(
                "SELECT client_order_id FROM execution_commands "
                "WHERE account_id=? AND kind=? AND status='CONFIRMED' "
                "AND payload LIKE ? ORDER BY rowid DESC LIMIT 1",
                (fid, kind, f'%"{symbol}"%'),
            )
            if row is None or not row["client_order_id"]:
                return None
            ord_dto = await audit.query_order(
                fid, symbol, orig_client_order_id=str(row["client_order_id"])
            )
            return int(ord_dto.order_id) if ord_dto is not None else None

        s1_oid = await latest_exchange_oid("BTCUSDT", "MARKET_OPEN")
        evidence["s1"] = {
            "order_id": s1_oid,
            "qty": str(pos_s1.position_amt),
            "expected_qty": str(expected_s1_qty),
            "margin_type": normalize_margin_type(pos_s1.margin_type),
            "leverage": pos_s1.leverage,
            "isolated_wallet": str(pos_s1.isolated_wallet),
        }
        print(f"[S1 PASS] BTCUSDT:LONG naked open: {evidence['s1']}")

        # =====================================================================
        # SCENARIO 2: Live TP & SL Attach + Replace-Before-Cancel
        # =====================================================================
        btc_mark_s2 = await _fetch_live_mark(pub_http, "BTCUSDT")
        sl1 = _round_tick(btc_mark_s2 * D("0.94"), btc_flt.tick_size, down=True)
        tp1 = _round_tick(btc_mark_s2 * D("1.06"), btc_flt.tick_size)
        btc_long_s2 = btc_long_s1.model_copy(
            update={
                "mark_price": float(btc_mark_s2),
                "sl_price": float(sl1),
                "tp_price": float(tp1),
            }
        )
        await push_confirmed([btc_long_s2])

        stops_s2 = await _leg_orders(audit, fid, "BTCUSDT", PosSide.LONG, "STOP_MARKET")
        tps_s2 = await _leg_orders(audit, fid, "BTCUSDT", PosSide.LONG, "TAKE_PROFIT_MARKET")
        assert len(stops_s2) == 1 and stops_s2[0].stop_price == sl1
        assert len(tps_s2) == 1 and tps_s2[0].stop_price == tp1
        sl1_oid = stops_s2[0].order_id
        sl1_coid = stops_s2[0].client_order_id
        tp1_oid = tps_s2[0].order_id

        # Move SL closer (+200 USD, still safely below mark) -> replace-before-cancel!
        sl2 = _round_tick(sl1 + D("200"), btc_flt.tick_size)
        assert sl2 < btc_mark_s2 * D("0.99")
        btc_long_s2b = btc_long_s2.model_copy(update={"sl_price": float(sl2)})
        await push_confirmed([btc_long_s2b])

        stops_s2b = await _leg_orders(audit, fid, "BTCUSDT", PosSide.LONG, "STOP_MARKET")
        tps_s2b = await _leg_orders(audit, fid, "BTCUSDT", PosSide.LONG, "TAKE_PROFIT_MARKET")
        assert len(stops_s2b) == 1 and stops_s2b[0].stop_price == sl2
        assert stops_s2b[0].order_id != sl1_oid
        assert len(tps_s2b) == 1 and tps_s2b[0].stop_price == tp1
        old_sl_state = await audit.query_order(fid, "BTCUSDT", orig_client_order_id=sl1_coid)
        assert old_sl_state is None or old_sl_state.status in {"CANCELED", "EXPIRED"}

        rep_s2 = await app.reconcile_all(reason="s2-steady")
        assert rep_s2.per_account == {fid: 0}, f"S2 steady sweep emitted commands: {rep_s2}"
        evidence["s2"] = {
            "sl1_oid": sl1_oid,
            "sl2_oid": stops_s2b[0].order_id,
            "tp_oid": tp1_oid,
            "sl1": str(sl1),
            "sl2": str(sl2),
            "tp1": str(tp1),
        }
        print(f"[S2 PASS] TP/SL attach & replace-before-cancel: {evidence['s2']}")

        # =====================================================================
        # SCENARIO 3: Scale-In + Isolated Margin Top-Up + Partial Close
        # =====================================================================
        # 3a. Scale-In (+50%: margin 500 -> 750, deposit_share 0.05 -> 0.075)
        btc_mark_s3 = await _fetch_live_mark(pub_http, "BTCUSDT")
        btc_long_s3a = btc_long_s2b.model_copy(
            update={
                "size": round(btc_long_s2b.size * 1.5, 6),
                "margin_usdt": 750.0,
                "mark_price": float(btc_mark_s3),
            }
        )
        await push_confirmed([btc_long_s3a])
        pos_s3a = await _find_pos(audit, fid, "BTCUSDT", PosSide.LONG)
        assert pos_s3a is not None and pos_s3a.position_amt > pos_s1.position_amt
        wallet_before_topup = pos_s3a.isolated_wallet
        assert wallet_before_topup is not None and wallet_before_topup > 0

        # 3b. Pure Isolated Margin Top-Up (same qty, margin 750 -> 1250, deposit_share -> 0.125)
        btc_long_s3b = btc_long_s3a.model_copy(update={"margin_usdt": 1250.0})
        await push_confirmed([btc_long_s3b])
        pos_s3b = await _find_pos(audit, fid, "BTCUSDT", PosSide.LONG)
        assert pos_s3b is not None
        assert pos_s3b.position_amt == pos_s3a.position_amt
        wallet_after_topup = pos_s3b.isolated_wallet
        assert wallet_after_topup is not None and wallet_after_topup > wallet_before_topup, (
            f"S3b isolatedWallet did not increase: before={wallet_before_topup} "
            f"after={wallet_after_topup}"
        )
        adj_rows = await app.db.fetchall(
            "SELECT status, payload FROM execution_commands "
            "WHERE account_id=? AND kind='ADJUST_MARGIN' AND status='CONFIRMED'",
            (fid,),
        )
        assert len(adj_rows) >= 1, "S3b expected CONFIRMED ADJUST_MARGIN command in journal"

        # Steady-state sweep MUST emit 0 commands (proves isolatedWallet uPnL immunity LIVE!)
        await asyncio.sleep(1.5)
        rep_s3b = await app.reconcile_all(reason="s3b-upnl-immunity")
        assert rep_s3b.per_account == {fid: 0}, f"S3b uPnL sweep emitted commands: {rep_s3b}"

        # 3c. Partial Close (~50%)
        btc_long_s3c = btc_long_s3b.model_copy(
            update={
                "size": round(btc_long_s3b.size * 0.5, 6),
                "margin_usdt": 625.0,
            }
        )
        await push_confirmed([btc_long_s3c])
        pos_s3c = await _find_pos(audit, fid, "BTCUSDT", PosSide.LONG)
        assert pos_s3c is not None and D(0) < pos_s3c.position_amt < pos_s3a.position_amt
        evidence["s3"] = {
            "qty_open": str(pos_s1.position_amt),
            "qty_scaled": str(pos_s3a.position_amt),
            "qty_partial": str(pos_s3c.position_amt),
            "isolated_wallet_before": str(wallet_before_topup),
            "isolated_wallet_after": str(wallet_after_topup),
            "isolated_wallet_delta": str(wallet_after_topup - wallet_before_topup),
        }
        print(f"[S3 PASS] Scale-In + Margin Top-Up + Partial Close: {evidence['s3']}")

        # =====================================================================
        # SCENARIO 4: Hedge Mode BTCUSDT LONG+SHORT + Dynamic Commodity CLUSDT
        # =====================================================================
        btc_mark_s4 = await _fetch_live_mark(pub_http, "BTCUSDT")
        cl_mark_s4 = await _fetch_live_mark(pub_http, "CLUSDT")
        short_sl = _round_tick(btc_mark_s4 * D("1.06"), btc_flt.tick_size)
        btc_short_s4 = make_pos(
            "BTCUSDT",
            PentagonSide.SHORT,
            leverage=20,
            margin_usdt=400.0,  # deposit_share=0.04
            entry_price=float(btc_mark_s4),
            mark_price=float(btc_mark_s4),
            sl_price=float(short_sl),
            tp_price=None,
        )
        # Leader sends CLUSDT at 50x -> AsterDex Testnet max_lev is 2x -> engine clamps to 2x!
        cl_long_s4 = make_pos(
            "CLUSDT",
            PentagonSide.LONG,
            leverage=50,
            margin_usdt=500.0,  # deposit_share=0.05 -> ~$50 margin * 2x / ~$86 = ~1.16 CL
            entry_price=float(cl_mark_s4),
            mark_price=float(cl_mark_s4),
            sl_price=None,
            tp_price=None,
        )
        await push_confirmed([btc_long_s3c, btc_short_s4, cl_long_s4])

        pos_s4_long = await _find_pos(audit, fid, "BTCUSDT", PosSide.LONG)
        pos_s4_short = await _find_pos(audit, fid, "BTCUSDT", PosSide.SHORT)
        pos_s4_cl = await _find_pos(audit, fid, "CLUSDT", PosSide.LONG)
        assert pos_s4_long is not None and pos_s4_long.position_amt > 0
        assert pos_s4_short is not None and pos_s4_short.position_amt < 0
        assert pos_s4_cl is not None and pos_s4_cl.position_amt > 0
        assert normalize_margin_type(pos_s4_cl.margin_type) == "ISOLATED"
        assert pos_s4_cl.leverage <= 2, (
            f"CLUSDT should clamp to venue max 2x, got {pos_s4_cl.leverage}"
        )
        cl_oid = await latest_exchange_oid("CLUSDT", "MARKET_OPEN")
        evidence["s4"] = {
            "btc_long_qty": str(pos_s4_long.position_amt),
            "btc_short_qty": str(pos_s4_short.position_amt),
            "cl_qty": str(pos_s4_cl.position_amt),
            "cl_leverage_clamped": pos_s4_cl.leverage,
            "cl_order_id": cl_oid,
            "cl_step": str(cl_flt.step_size),
        }
        print(f"[S4 PASS] Hedge Mode + Dynamic CLUSDT: {evidence['s4']}")

        # =====================================================================
        # SCENARIO 5: Scrolled-Viewport Freeze (is_scrolled=True) + Visible Open
        # =====================================================================
        eth_mark_s5 = await _fetch_live_mark(pub_http, "ETHUSDT")
        eth_long_s5 = make_pos(
            "ETHUSDT",
            PentagonSide.LONG,
            leverage=20,
            margin_usdt=400.0,  # deposit_share=0.04
            entry_price=float(eth_mark_s5),
            mark_price=float(eth_mark_s5),
            sl_price=None,
            tp_price=None,
        )
        # Viewport shows ONLY BTCUSDT:SHORT + new ETHUSDT:LONG (position_count=4 -> scrolled!)
        # BTCUSDT:LONG and CLUSDT:LONG are off-screen and MUST stay OPEN!
        await push_confirmed(
            [btc_short_s4, eth_long_s5],
            position_count=4,
        )
        assert app.bridge_source.state.is_scrolled is True
        pos_s5_btc_long = await _find_pos(audit, fid, "BTCUSDT", PosSide.LONG)
        pos_s5_cl = await _find_pos(audit, fid, "CLUSDT", PosSide.LONG)
        pos_s5_btc_short = await _find_pos(audit, fid, "BTCUSDT", PosSide.SHORT)
        pos_s5_eth = await _find_pos(audit, fid, "ETHUSDT", PosSide.LONG)
        assert (
            pos_s5_btc_long is not None and pos_s5_btc_long.position_amt == pos_s4_long.position_amt
        )
        assert pos_s5_cl is not None and pos_s5_cl.position_amt == pos_s4_cl.position_amt
        assert (
            pos_s5_btc_short is not None
            and pos_s5_btc_short.position_amt == pos_s4_short.position_amt
        )
        assert pos_s5_eth is not None and pos_s5_eth.position_amt > 0
        evidence["s5"] = {
            "frozen_btc_long": str(pos_s5_btc_long.position_amt),
            "frozen_cl_long": str(pos_s5_cl.position_amt),
            "opened_eth_long": str(pos_s5_eth.position_amt),
            "eth_step": str(eth_flt.step_size),
        }
        print(f"[S5 PASS] Scrolled-viewport freeze + visible ETHUSDT open: {evidence['s5']}")

        # Unscroll back to full visibility (close CLUSDT cleanly to keep S6/S7 focused).
        await push_confirmed([btc_long_s3c, btc_short_s4, eth_long_s5], position_count=3)
        assert await _find_pos(audit, fid, "CLUSDT", PosSide.LONG) is None

        # =====================================================================
        # SCENARIO 6: Manual External Close Latch (ETHUSDT:LONG) -> ZERO Prompt
        # =====================================================================
        eth_before_manual = await _find_pos(audit, fid, "ETHUSDT", PosSide.LONG)
        assert eth_before_manual is not None and eth_before_manual.position_amt > 0
        manual_close_order = await audit.place_order(
            fid,
            PlaceOrderRequest(
                symbol="ETHUSDT",
                side=Side.SELL,
                type="MARKET",
                quantity=abs(eth_before_manual.position_amt),
                reduce_only=False,
                position_side=PosSide.LONG,
                new_client_order_id=f"manual-ext-{time.time_ns()}"[:36],
                new_order_resp_type="RESULT",
            ),
        )
        await asyncio.sleep(1.0)
        assert await _find_pos(audit, fid, "ETHUSDT", PosSide.LONG) is None

        # Leader scales-in on ETHUSDT:LONG -> follower MUST stay FLAT with ZERO Re-Entry Prompt!
        eth_scaled = eth_long_s5.model_copy(
            update={"size": round(eth_long_s5.size * 1.5, 6), "margin_usdt": 600.0}
        )
        await push_confirmed([btc_long_s3c, btc_short_s4, eth_scaled], position_count=3)
        await runtime.reconcile_all()

        assert await _find_pos(audit, fid, "ETHUSDT", PosSide.LONG) is None
        eth_prompts = await app.db.fetchall(
            "SELECT * FROM reentry_prompts WHERE account_id=? AND symbol='ETHUSDT'", (fid,)
        )
        assert len(eth_prompts) == 0, f"S6 manual close emitted unexpected prompt: {eth_prompts}"
        eth_outbox = await app.db.fetchall(
            "SELECT * FROM notification_outbox WHERE account_id=? AND kind='REENTRY_PROMPT' "
            "AND text LIKE '%ETHUSDT%'",
            (fid,),
        )
        assert len(eth_outbox) == 0
        evidence["s6"] = {
            "manual_close_oid": manual_close_order.order_id,
            "eth_qty_after_scalein": "0",
            "eth_reentry_prompts": 0,
        }
        print(f"[S6 PASS] Manual external close latched, 0 prompts: {evidence['s6']}")

        # =====================================================================
        # SCENARIO 7: Own-SL External Close -> Telegram Re-Entry Prompt -> Confirm
        # =====================================================================
        # Tick-hugging ratchet via the real Signal Bridge so the bot's OWN linked
        # STOP_MARKET on BTCUSDT:LONG fills natively on AsterDex Testnet!
        btc_leg_before_sl = await _find_pos(audit, fid, "BTCUSDT", PosSide.LONG)
        assert btc_leg_before_sl is not None and btc_leg_before_sl.position_amt > 0

        filled_sl_order_id: int | None = None
        filled_sl_coid: str | None = None
        tracked_sl_coids: list[str] = []
        sl_deadline = time.monotonic() + 240.0
        ratchet_step = 0
        cur_btc_long = btc_long_s3c

        while time.monotonic() < sl_deadline:
            live_pos = await _find_pos(audit, fid, "BTCUSDT", PosSide.LONG)
            if live_pos is None:
                # Check all linked bot STOP_MARKET orders to prove real exchange SL FILLED!
                for cand_coid in reversed(tracked_sl_coids):
                    q = await audit.query_order(fid, "BTCUSDT", orig_client_order_id=cand_coid)
                    if q is not None and str(q.status).upper() == "FILLED":
                        filled_sl_order_id = int(q.order_id)
                        filled_sl_coid = cand_coid
                        break
                if filled_sl_order_id is not None:
                    break
                # Also inspect all order_links for BTCUSDT LONG PLACE_STOP
                active_tr = await app.trades.active_trade("BTCUSDT", "LONG")
                if active_tr is not None:
                    for lnk in reversed(await app.links.by_trade(int(active_tr["trade_id"]))):
                        if lnk["account_id"] == fid and lnk["kind"] == "PLACE_STOP":
                            coid = str(lnk["follower_client_order_id"])
                            q = await audit.query_order(fid, "BTCUSDT", orig_client_order_id=coid)
                            if q is not None and str(q.status).upper() == "FILLED":
                                filled_sl_order_id = int(q.order_id)
                                filled_sl_coid = coid
                                break
                if filled_sl_order_id is not None:
                    break
                pytest.fail(
                    "S7: BTCUSDT:LONG became flat without a confirmed FILLED bot STOP_MARKET"
                )

            mark_now = await _fetch_live_mark(pub_http, "BTCUSDT")
            tight_sl = _round_tick(mark_now, btc_flt.tick_size, down=True)
            if tight_sl >= mark_now:
                tight_sl -= btc_flt.tick_size
            # Leave 1 tick clearance so Aster accepts without -2021 immediate trigger.
            tight_sl -= btc_flt.tick_size

            existing_stops = await _leg_orders(audit, fid, "BTCUSDT", PosSide.LONG, "STOP_MARKET")
            for s_ord in existing_stops:
                if s_ord.client_order_id not in tracked_sl_coids:
                    tracked_sl_coids.append(s_ord.client_order_id)

            need_ratchet = not existing_stops or (
                tight_sl > existing_stops[-1].stop_price + btc_flt.tick_size
            )
            if need_ratchet:
                ratchet_step += 1
                cur_btc_long = cur_btc_long.model_copy(
                    update={"mark_price": float(mark_now), "sl_price": float(tight_sl)}
                )
                print(
                    f"[S7 ratchet #{ratchet_step}] mark={mark_now} pushing tight SL={tight_sl} "
                    f"(current_stops={[str(s.stop_price) for s in existing_stops]})"
                )
                await push_confirmed([cur_btc_long, btc_short_s4, eth_scaled], position_count=3)
                for s_ord in await _leg_orders(audit, fid, "BTCUSDT", PosSide.LONG, "STOP_MARKET"):
                    if s_ord.client_order_id not in tracked_sl_coids:
                        tracked_sl_coids.append(s_ord.client_order_id)

            await asyncio.sleep(2.0)

        assert filled_sl_order_id is not None and filled_sl_coid is not None, (
            "S7 timed out waiting for real Testnet STOP_MARKET fill on BTCUSDT:LONG"
        )
        assert await _find_pos(audit, fid, "BTCUSDT", PosSide.LONG) is None

        # Restore safe SL distance on leader so the breached-SL reentry-deferral guard
        # never races Testnet mark jitter, while confirming moving SL does NOT auto-reenter!
        mark_reenter = await _fetch_live_mark(pub_http, "BTCUSDT")
        safe_reenter_sl = _round_tick(mark_reenter * D("0.94"), btc_flt.tick_size, down=True)
        cur_btc_long = cur_btc_long.model_copy(
            update={"mark_price": float(mark_reenter), "sl_price": float(safe_reenter_sl)}
        )
        await push_confirmed([cur_btc_long, btc_short_s4, eth_scaled], position_count=3)

        # Reconcile -> observe own-SL close, keep auto re-entry OFF, emit ONE REENTRY_PROMPT!
        await runtime.reconcile_all()
        assert await _find_pos(audit, fid, "BTCUSDT", PosSide.LONG) is None

        pending_prompts = await app.reentry_prompts.pending_for_account(fid)
        assert len(pending_prompts) == 1, f"expected 1 pending prompt, got {pending_prompts}"
        prompt = pending_prompts[0]
        assert prompt.symbol == "BTCUSDT"
        assert prompt.pos_side == "LONG"
        assert prompt.cause == "SL"
        assert prompt.telegram_user_id == OWNER_TG_ID

        outbox_prompts = await app.db.fetchall(
            "SELECT * FROM notification_outbox WHERE account_id=? AND kind='REENTRY_PROMPT'",
            (fid,),
        )
        assert len(outbox_prompts) == 1
        assert outbox_prompts[0]["action"] == "reentry_prompt"
        assert outbox_prompts[0]["trade_ref"] == prompt.token
        kb = reentry_keyboard(prompt.token)
        assert kb is not None
        kb_labels = [btn.text for row in kb.inline_keyboard for btn in row]
        assert kb_labels == ["🔄 Перезайти обратно", "⏭ Пропустить"]

        # Repeat reconcile MUST emit 0 commands & 0 duplicate prompts while auto re-entry is OFF.
        rep_s7_hold = await app.reconcile_all(reason="s7-hold-flat")
        assert rep_s7_hold.per_account == {fid: 0}
        assert await _find_pos(audit, fid, "BTCUSDT", PosSide.LONG) is None
        assert (
            len(
                await app.db.fetchall(
                    "SELECT id FROM notification_outbox "
                    "WHERE account_id=? AND kind='REENTRY_PROMPT'",
                    (fid,),
                )
            )
            == 1
        )

        # Operator clicks one-click Confirm Re-Entry -> immediate live re-entry on Testnet!
        decision = await service.confirm_reentry(OWNER_TG_ID, prompt.token)
        assert decision.decision == "confirmed"
        assert decision.account_id == fid
        assert decision.symbol == "BTCUSDT"
        assert decision.pos_side == "LONG"
        assert decision.cause == "SL"

        pos_s7_reentered = await _find_pos(audit, fid, "BTCUSDT", PosSide.LONG)
        assert pos_s7_reentered is not None and pos_s7_reentered.position_amt > 0
        reenter_stops = await _leg_orders(audit, fid, "BTCUSDT", PosSide.LONG, "STOP_MARKET")
        assert len(reenter_stops) == 1 and reenter_stops[0].stop_price == safe_reenter_sl
        reenter_oid = await latest_exchange_oid("BTCUSDT", "MARKET_OPEN")
        evidence["s7"] = {
            "filled_sl_oid": filled_sl_order_id,
            "prompt_token_len": len(prompt.token),
            "kb_labels": kb_labels,
            "reentered_qty": str(pos_s7_reentered.position_amt),
            "reentered_oid": reenter_oid,
            "reentered_sl_oid": reenter_stops[0].order_id,
        }
        print(f"[S7 PASS] Own-SL -> Re-Entry Prompt -> Confirm live re-entry: {evidence['s7']}")

        # =====================================================================
        # SCENARIO 8: Stale Heartbeat Close-Only -> Recovery -> 54h Slice -> Flat
        # =====================================================================
        # 8a. Stop publisher heartbeats past bridge_stale_seconds (4s) -> stale / close-only!
        await publisher.close()
        publisher = None

        stale_deadline = time.monotonic() + 12.0
        while time.monotonic() < stale_deadline:
            await app._check_bridge_health()
            if not app.ready and not app._master_entry_admitted():
                break
            await asyncio.sleep(0.5)
        assert app.ready is False
        assert app._master_entry_admitted() is False
        assert await app.settings.get_flag("degraded_reason") == "bridge-stale"

        auth_headers = {"Authorization": f"Bearer {BRIDGE_TOKEN}"}
        async with httpx.AsyncClient(base_url=app.bridge_server.base_url, timeout=5.0) as bcli:
            health_stale = (await bcli.get(HEALTH_PATH, headers=auth_headers)).json()
            assert health_stale["bridge_stale"] is True

        # Attempt reconcile with a new XAUUSDT leg while stale -> MUST block new open!
        from copytradeaster.bridge.protocol import BridgePositionPayload
        from copytradeaster.bridge.source import _to_position_state

        xau_mark = await _fetch_live_mark(pub_http, "XAUUSDT")
        stale_snap = app.bridge_source.state.snapshot_copy()
        xau_key, xau_pos_state = _to_position_state(
            BridgePositionPayload.model_validate(
                {
                    "symbol": "XAUUSDT",
                    "pos_side": "LONG",
                    "margin_type": "ISOLATED",
                    "leverage": 10,
                    "qty": "0.1",
                    "entry_price": format(xau_mark, "f"),
                    "mark_price": format(xau_mark, "f"),
                    "margin_usdt": "500",
                    "deposit_share": "0.05000000",
                }
            )
        )
        stale_snap.positions[xau_key] = xau_pos_state
        await app.reconciler.reconcile(stale_snap, reason="s8-stale-block-check")
        assert await _find_pos(audit, fid, "XAUUSDT", PosSide.LONG) is None

        # Restart publisher (new epoch): heartbeat alone MUST stay fail-closed until full
        # master-state resync arrives (Wave 1-5 epoch-mismatch resync guard), then recover READY.
        active_tracker = tracker
        publisher = SignalBridgePublisher(
            base_url=app.bridge_server.base_url,
            token=BRIDGE_TOKEN,
            heartbeat_seconds=1.5,
            timeout_seconds=10.0,
            state_provider=lambda: (True, len(active_tracker.active_positions)),
        )
        await publisher.start()
        await asyncio.sleep(1.8)
        assert app.ready is False and app._master_entry_admitted() is False
        await push_confirmed([cur_btc_long, btc_short_s4, eth_scaled], position_count=3)
        rec_deadline = time.monotonic() + 10.0
        while time.monotonic() < rec_deadline:
            if app.ready and app._master_entry_admitted():
                break
            await asyncio.sleep(0.3)
        assert app.ready is True and app._master_entry_admitted() is True

        # Clean close S1-S7 legs before replaying real 54h snapshot slice.
        await push_confirmed([], screen_state=ScreenState.NO_POSITIONS, position_count=0)
        await _assert_all_flat(audit, fid)

        # 8b. Replay real chronological slice from 54h Boost dataset (idx 40..49)
        assert SNAPSHOTS_54H_PATH.exists(), f"54h snapshots missing: {SNAPSHOTS_54H_PATH}"
        raw_54h = json.loads(SNAPSHOTS_54H_PATH.read_text(encoding="utf-8"))
        slice_indices = (40, 41, 42, 43, 44, 48, 49)
        live_btc_anchor = await _fetch_live_mark(pub_http, "BTCUSDT")
        replay_tracker = PositionTracker(confirm_frames=2)
        active_tracker = replay_tracker

        def _remap_snapshot_to_live(raw_item: dict[str, Any], live_mark: D):
            snap_dict = dict(raw_item.get("snapshot") or {})
            parsed = PositionSnapshot.model_validate(snap_dict)
            remapped_positions = []
            for p in parsed.positions:
                ref = D(str(p.avg_entry_price)) if p.avg_entry_price > 0 else D("1")
                scale = live_mark / ref
                new_entry = _round_tick(D(str(p.avg_entry_price)) * scale, btc_flt.tick_size)
                new_mark = _round_tick(D(str(p.mark_price)) * scale, btc_flt.tick_size)
                new_sl = (
                    _round_tick(D(str(p.sl_price)) * scale, btc_flt.tick_size)
                    if p.sl_price is not None
                    else None
                )
                new_tp = (
                    _round_tick(D(str(p.tp_price)) * scale, btc_flt.tick_size)
                    if p.tp_price is not None
                    else None
                )
                new_liq = (
                    _round_tick(D(str(p.est_liq_price)) * scale, btc_flt.tick_size)
                    if p.est_liq_price is not None
                    else None
                )
                remapped_positions.append(
                    p.model_copy(
                        update={
                            "avg_entry_price": float(new_entry),
                            "mark_price": float(new_mark),
                            "sl_price": float(new_sl) if new_sl is not None else None,
                            "tp_price": float(new_tp) if new_tp is not None else None,
                            "est_liq_price": float(new_liq) if new_liq is not None else None,
                        }
                    )
                )
            return parsed.model_copy(
                update={"captured_at": _next_ts(), "positions": remapped_positions}
            )

        slice_opened_qty = D(0)
        slice_tp_attached = False
        for idx in slice_indices:
            remapped = _remap_snapshot_to_live(raw_54h["snapshots"][idx], live_btc_anchor)
            evs = replay_tracker.process_snapshot(remapped)
            is_scr, pcnt, wire_pos = select_bridge_positions(
                remapped, replay_tracker.positions_list()
            )
            publisher.publish_state(
                captured_at=remapped.captured_at,
                stream_is_live=True,
                is_scrolled=is_scr,
                position_count=pcnt,
                assets_value_usdt=replay_tracker.last_assets_value,
                positions=wire_pos,
                events=evs,
                active_positions=len(replay_tracker.active_positions),
            )
            assert await publisher.wait_until_idle(timeout=15.0)
            await app.wait_master_deltas(timeout_s=60.0)
            await app.executor.wait_until_idle(fid)
            if idx == 41:
                assert await _find_pos(audit, fid, "BTCUSDT", PosSide.SHORT) is None
            elif idx == 42:
                p42 = await _find_pos(audit, fid, "BTCUSDT", PosSide.SHORT)
                assert p42 is not None and p42.position_amt < 0
                assert p42.leverage == 50
                slice_opened_qty = p42.position_amt
            elif idx == 43:
                tps_43 = await _leg_orders(
                    audit, fid, "BTCUSDT", PosSide.SHORT, "TAKE_PROFIT_MARKET"
                )
                assert len(tps_43) == 1
                slice_tp_attached = True

        assert slice_opened_qty < 0 and slice_tp_attached is True
        # After idx 48 & 49 (2-frame confirmed NO_POSITIONS close), follower MUST be 100% FLAT!
        await _assert_all_flat(audit, fid)
        active_tracker = tracker

        # =====================================================================
        # SCENARIO 9: Mid-Profit Hedge Mode 1:1 Join & Liquidation Parity
        # (Mirrors Rast live Day 5 Boost: deep-profit 50x Long + near-entry 50x Short)
        # =====================================================================
        btc_mark_s9 = await _fetch_live_mark(pub_http, "BTCUSDT")
        bal_s9 = await audit.balance(fid)
        eq_s9 = next(b.balance for b in bal_s9 if b.asset == "USDT")
        # Leader has identical equity to follower (1:1 deposit ratio) with:
        # - Long entered 3.0% below live mark, 1.14x extra isolated margin, SL 3.6% below live mark
        # - Short entered 0.1% above live mark, 1.03x margin cushion, SL 1.0% above live mark
        s9_qty = D("0.100")
        long_entry_s9 = _round_tick(btc_mark_s9 * D("0.970"), btc_flt.tick_size)
        long_sl_s9 = _round_tick(btc_mark_s9 * D("0.964"), btc_flt.tick_size, down=True)
        long_tp_s9 = _round_tick(btc_mark_s9 * D("1.080"), btc_flt.tick_size)
        long_margin_s9 = float((s9_qty * long_entry_s9 / D(50) * D("1.14")).quantize(D("0.01")))

        short_entry_s9 = _round_tick(btc_mark_s9 * D("1.001"), btc_flt.tick_size)
        short_sl_s9 = _round_tick(btc_mark_s9 * D("1.010"), btc_flt.tick_size)
        short_tp_s9 = _round_tick(btc_mark_s9 * D("0.968"), btc_flt.tick_size, down=True)
        short_margin_s9 = float((s9_qty * short_entry_s9 / D(50) * D("1.03")).quantize(D("0.01")))

        s9_long = make_pos(
            "BTCUSDT",
            PentagonSide.LONG,
            leverage=50,
            margin_usdt=long_margin_s9,
            entry_price=float(long_entry_s9),
            mark_price=float(btc_mark_s9),
            size=float(s9_qty),
            sl_price=float(long_sl_s9),
            tp_price=float(long_tp_s9),
        )
        s9_short = make_pos(
            "BTCUSDT",
            PentagonSide.SHORT,
            leverage=50,
            margin_usdt=short_margin_s9,
            entry_price=float(short_entry_s9),
            mark_price=float(btc_mark_s9),
            size=float(s9_qty),
            sl_price=float(short_sl_s9),
            tp_price=float(short_tp_s9),
        )
        await push_confirmed([s9_long, s9_short], assets_value_usdt=float(eq_s9))

        p9_long = await _find_pos(audit, fid, "BTCUSDT", PosSide.LONG)
        p9_short = await _find_pos(audit, fid, "BTCUSDT", PosSide.SHORT)
        assert p9_long is not None and p9_short is not None
        # 1. Exact 1:1 Hedge lock qty (0.100 vs 0.100 — NOT inflated by 1.14x extra margin!)
        assert p9_long.position_amt == s9_qty, f"S9 long qty={p9_long.position_amt} != {s9_qty}"
        assert p9_short.position_amt == -s9_qty, (
            f"S9 short qty={p9_short.position_amt} != {-s9_qty}"
        )
        assert p9_long.leverage == 50 and p9_short.leverage == 50
        # 2. Immediate post-open isolatedWallet top-up moved Long liquidation BELOW leader SL!
        assert p9_long.isolated_wallet is not None
        base_long_im = s9_qty * p9_long.entry_price / D(50)
        assert p9_long.isolated_wallet > base_long_im + D("100"), (
            f"S9 Long isolatedWallet was NOT topped up: wallet={p9_long.isolated_wallet} "
            f"vs base_im={base_long_im}"
        )
        assert p9_long.liquidation_price > 0 and p9_long.liquidation_price < long_sl_s9, (
            f"S9 Long liq={p9_long.liquidation_price} MUST be safely below SL={long_sl_s9}"
        )
        assert p9_short.liquidation_price > short_sl_s9, (
            f"S9 Short liq={p9_short.liquidation_price} MUST be safely above SL={short_sl_s9}"
        )
        # 3. Steady-state sweep emits 0 commands (zero margin stripping / zero tick jitter!)
        await asyncio.sleep(1.5)
        rep_s9 = await app.reconcile_all(reason="s9-mid-join-steady")
        assert rep_s9.per_account == {fid: 0}, f"S9 steady sweep emitted commands: {rep_s9}"

        evidence["s9"] = {
            "long_qty": str(p9_long.position_amt),
            "short_qty": str(p9_short.position_amt),
            "long_entry": str(p9_long.entry_price),
            "long_sl": str(long_sl_s9),
            "long_liq": str(p9_long.liquidation_price),
            "long_isolated_wallet": str(p9_long.isolated_wallet),
            "short_entry": str(p9_short.entry_price),
            "short_sl": str(short_sl_s9),
            "short_liq": str(p9_short.liquidation_price),
            "short_isolated_wallet": str(p9_short.isolated_wallet),
        }
        print(f"[S9 PASS] Mid-Profit Hedge 1:1 Join & Liquidation Parity: {evidence['s9']}")

        # 8c. Explicit final empty unscrolled frame + zero-command steady check
        await push_confirmed([], screen_state=ScreenState.NO_POSITIONS, position_count=0)
        rep_final = await app.reconcile_all(reason="s8-final-flat")
        assert rep_final.per_account == {fid: 0}
        await _assert_all_flat(audit, fid)

        total_confirmed = await app.db.fetchone(
            "SELECT COUNT(*) AS cnt FROM execution_commands "
            "WHERE account_id=? AND status='CONFIRMED'",
            (fid,),
        )
        evidence["s8"] = {
            "stale_blocked_xau": True,
            "recovered_ready": True,
            "slice_54h_btc_short_qty": str(slice_opened_qty),
            "slice_54h_tp_attached": slice_tp_attached,
            "final_flat": True,
            "total_confirmed_commands": int(total_confirmed["cnt"]) if total_confirmed else 0,
        }
        print(f"[S8 PASS] Stale guard + 54h real slice + 100% FLAT: {evidence['s8']}")
        print(f"[EVIDENCE SUMMARY] {json.dumps(evidence, sort_keys=True)}")
    finally:
        if publisher is not None:
            with contextlib.suppress(Exception):
                await publisher.close()
        with contextlib.suppress(Exception):
            await process.shutdown()
        # Unconditional post-shutdown all-symbol flatten + independent signed flat audit!
        cleanup_db = Database(scratch_db)
        await cleanup_db.connect()
        try:
            cleanup_creds = SqliteCredentials(
                cleanup_db, cfg.encryption_key_bytes(), trading_chain_id=714
            )
            await cleanup_creds.load()
            cleanup_client = AsterClient(
                audit_http,
                cfg.rest_base_url,
                RateLimits(2400, 1200, 300),
                cleanup_creds,
                cleanup_creds,
                NonceStore(cleanup_db),
                dry_run=False,
            )
            await _flatten_all_symbols(cleanup_client, fid)
            await _assert_all_flat(cleanup_client, fid)
        finally:
            with contextlib.suppress(Exception):
                await cleanup_db.close()
            with contextlib.suppress(Exception):
                await audit_http.aclose()
            with contextlib.suppress(Exception):
                await pub_http.aclose()
