"""Full end-to-end Signal Bridge integration tests over real App + aiohttp + FakeAster."""

from __future__ import annotations

from decimal import Decimal as D
from pathlib import Path
from typing import Any

import httpx
from eth_account import Account

from copytradeaster.app import App
from copytradeaster.bridge import HEALTH_PATH, HEARTBEAT_PATH, MASTER_STATE_PATH
from copytradeaster.config import Settings
from copytradeaster.domain.models import PositionKey, PosSide, RiskPolicy, SymbolFilters
from tests.integration.fake_aster import FakeAster, FakeOrder, btc_filters

BRIDGE_TOKEN = "e2e-signal-bridge-secret-token"
EPOCH = "ps-20261127T120000Z-deadbeef"


def _sym_filters(symbol: str, *, step: str = "0.01", tick: str = "0.01") -> SymbolFilters:
    return SymbolFilters(
        symbol=symbol,
        tick_size=D(tick),
        step_size=D(step),
        min_qty=D(step),
        max_qty=D("100000"),
        market_max_qty=D("50000"),
        min_notional=D("5"),
    )


def _pos(
    symbol: str,
    pos_side: str,
    qty: str,
    *,
    entry: str,
    mark: str | None = None,
    leverage: int = 50,
    margin_type: str = "ISOLATED",
    margin_usdt: str,
    deposit_share: str | None,
    sl_price: str | None = None,
    tp_price: str | None = None,
    est_liq_price: str | None = None,
) -> dict[str, Any]:
    return {
        "symbol": symbol,
        "pos_side": pos_side,
        "margin_type": margin_type,
        "leverage": leverage,
        "qty": qty,
        "entry_price": entry,
        "mark_price": mark if mark is not None else entry,
        "margin_usdt": margin_usdt,
        "deposit_share": deposit_share,
        "tp_price": tp_price,
        "sl_price": sl_price,
        "est_liq_price": est_liq_price,
    }


def _state_payload(
    seq: int,
    positions: list[dict[str, Any]],
    *,
    epoch: str = EPOCH,
    stream_is_live: bool = True,
    is_scrolled: bool = False,
    position_count: int | None = None,
    assets_value_usdt: str | None = "10000",
    events: list[dict[str, Any]] | None = None,
) -> dict[str, Any]:
    return {
        "schema_version": 1,
        "source": "pentagonstream",
        "epoch": epoch,
        "seq": seq,
        "sent_at_ms": 1795694400000 + seq * 1000,
        "captured_at_ms": 1795694400000 + seq * 1000,
        "stream_is_live": stream_is_live,
        "is_scrolled": is_scrolled,
        "position_count": len(positions)
        if position_count is None and not is_scrolled
        else position_count,
        "assets_value_usdt": assets_value_usdt,
        "positions": positions,
        "events": events or [],
    }


def _heartbeat_payload(
    seq: int,
    active_positions: int,
    *,
    epoch: str = EPOCH,
    stream_is_live: bool = True,
) -> dict[str, Any]:
    return {
        "schema_version": 1,
        "source": "pentagonstream",
        "epoch": epoch,
        "seq": seq,
        "sent_at_ms": 1795694400000 + seq * 1000,
        "stream_is_live": stream_is_live,
        "active_positions": active_positions,
    }


def _active_orders(
    fake: FakeAster, account_id: str, symbol: str, pos_side: PosSide, order_type: str
) -> list[FakeOrder]:
    return [
        o
        for key, o in fake.orders.items()
        if key.startswith(f"{account_id}|")
        and o.status == "NEW"
        and o.symbol == symbol
        and o.position_side == pos_side
        and o.type == order_type
    ]


class _Clock:
    def __init__(self, start: float = 5000.0) -> None:
        self.now = start

    def __call__(self) -> float:
        return self.now

    def advance(self, seconds: float) -> None:
        self.now += seconds


async def _seed_follower_without_master(app: App, account_id: str = "copyc1") -> None:
    """Populate ONLY a follower wallet in SQLite — deliberately NO Aster 'main' master wallet."""
    await app.db.connect()
    await app.db.migrate()
    signer = Account.from_key("0x" + "22" * 32)
    user = Account.from_key("0x" + "11" * 32)
    await app.credentials.import_identity(
        account_id=account_id,
        user=user.address,
        signer_private_key_hex=signer.key.hex(),
        role="follower",
        label=account_id,
    )
    await app.settings.upsert_policy(
        RiskPolicy(
            risk_percent=D("0.01"),
            max_leverage=50,
            max_entry_deviation_pct=D("0.05"),
            enabled=True,
            allow_new_entries=True,
        ),
        account_id,
    )


async def test_signal_bridge_full_lifecycle_e2e_fake(tmp_path: Path):
    """Full App(master_source='signal_bridge') + real aiohttp SignalBridgeServer + FakeAster:
    boot without master wallet -> open (no SL) -> TP/SL attach -> scale-in -> isolated margin
    top-up -> Hedge Mode Long+Short -> scrolled freeze + dynamic open -> stale heartbeat block
    -> recovery -> close -> clean shutdown."""
    clock = _Clock()
    cfg = Settings(
        _env_file=None,
        encryption_key="ab" * 32,
        db_path=tmp_path / "bridge_e2e.sqlite3",
        log_path=tmp_path / "logs" / "bridge_e2e.log",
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
        bridge_stale_seconds=10,
        reconcile_interval_s=3600,
    )
    app = App(cfg, bridge_port=0, bridge_clock=clock)

    fake = FakeAster(fill_price=D("100000"))
    fake.deduct_used_margin = True
    fake.add_account("copyc1", D("1000"))
    fake.symbol_prices.update(
        {
            "BTCUSDT": D("100000"),
            "CLUSDT": D("70"),
            "XAUUSDT": D("2500"),
        }
    )
    fake.max_leverages.update({"BTCUSDT": 100, "CLUSDT": 50, "XAUUSDT": 50})
    fake.extra_symbols.update(
        {
            "BTCUSDT": btc_filters(),
            "CLUSDT": _sym_filters("CLUSDT", step="0.1", tick="0.01"),
            "XAUUSDT": _sym_filters("XAUUSDT", step="0.01", tick="0.1"),
        }
    )

    # Guard: projector.rebuild_full MUST NEVER be called in signal_bridge mode.
    async def _forbid_rebuild(*_args, **_kwargs):
        raise AssertionError("projector.rebuild_full must not run in signal_bridge mode")

    app.projector.rebuild_full = _forbid_rebuild  # type: ignore[method-assign]
    app.master_client = fake  # type: ignore[assignment]
    app._make_client = lambda: fake  # type: ignore[method-assign]

    await _seed_follower_without_master(app, "copyc1")
    assert await app.db.fetchone("SELECT * FROM accounts WHERE id='main'") is None

    await app.start()
    try:
        assert app.stream is None
        assert app.bridge_server is not None and app.bridge_server.is_running
        assert app.bridge_source is not None
        # Boot starts close-only until first valid master-state arrives
        assert app.ready is False
        assert app._master_entry_admitted() is False
        assert await app.settings.get_flag("degraded_reason") == "bridge-awaiting-initial-state"

        auth = {"Authorization": f"Bearer {BRIDGE_TOKEN}"}
        async with httpx.AsyncClient(base_url=app.bridge_server.base_url, timeout=5.0) as client:
            # Unauthorized rejected
            assert (await client.get(HEALTH_PATH)).status_code == 401
            h0 = (await client.get(HEALTH_PATH, headers=auth)).json()
            assert h0["has_initial_state"] is False
            assert h0["bridge_stale"] is True

            # 1. Open BTCUSDT LONG (no SL / naked 50x Isolated, deposit_share=0.25)
            btc_open = _pos(
                "BTCUSDT",
                "LONG",
                "1.25",
                entry="100000",
                leverage=50,
                margin_usdt="2500",
                deposit_share="0.25000000",
                sl_price=None,
                tp_price=None,
            )
            r1 = await client.post(
                MASTER_STATE_PATH, headers=auth, json=_state_payload(1, [btc_open])
            )
            assert r1.status_code == 200
            assert r1.json()["status"] == "applied"
            await app.wait_master_deltas()

            assert app.ready is True
            assert app._master_entry_admitted() is True
            assert await app.settings.get_flag("degraded_active") == "false"
            assert fake.positions[("copyc1", "BTCUSDT:LONG")] == D("0.125")
            assert fake.margin_types[("copyc1", "BTCUSDT")] == "ISOLATED"
            assert fake.symbol_leverages[("copyc1", "BTCUSDT")] == 50
            assert _active_orders(fake, "copyc1", "BTCUSDT", PosSide.LONG, "STOP_MARKET") == []
            assert (
                _active_orders(fake, "copyc1", "BTCUSDT", PosSide.LONG, "TAKE_PROFIT_MARKET") == []
            )
            assert len(await app.trades.all_open()) == 1

            # 2. Attach SL + TP
            btc_prot = _pos(
                "BTCUSDT",
                "LONG",
                "1.25",
                entry="100000",
                leverage=50,
                margin_usdt="2500",
                deposit_share="0.25000000",
                sl_price="98500",
                tp_price="105000",
            )
            r2 = await client.post(
                MASTER_STATE_PATH, headers=auth, json=_state_payload(2, [btc_prot])
            )
            assert r2.status_code == 200
            await app.wait_master_deltas()

            stops = _active_orders(fake, "copyc1", "BTCUSDT", PosSide.LONG, "STOP_MARKET")
            tps = _active_orders(fake, "copyc1", "BTCUSDT", PosSide.LONG, "TAKE_PROFIT_MARKET")
            assert len(stops) == 1 and stops[0].stop_price == D("98500")
            assert len(tps) == 1 and tps[0].stop_price == D("105000")
            assert fake.positions[("copyc1", "BTCUSDT:LONG")] == D("0.125")

            # 3. Scale-in BTCUSDT LONG (1.25 -> 1.75, deposit_share 0.25 -> 0.35)
            btc_scaled = _pos(
                "BTCUSDT",
                "LONG",
                "1.75",
                entry="100000",
                leverage=50,
                margin_usdt="3500",
                deposit_share="0.35000000",
                sl_price="98500",
                tp_price="105000",
            )
            r3 = await client.post(
                MASTER_STATE_PATH, headers=auth, json=_state_payload(3, [btc_scaled])
            )
            assert r3.status_code == 200
            await app.wait_master_deltas()
            assert fake.positions[("copyc1", "BTCUSDT:LONG")] == D("0.175")

            # 4. Isolated margin top-up (qty stays 1.75, margin 3500 -> 4500, deposit_share -> 0.45)
            btc_topup = _pos(
                "BTCUSDT",
                "LONG",
                "1.75",
                entry="100000",
                leverage=50,
                margin_usdt="4500",
                deposit_share="0.45000000",
                sl_price="98500",
                tp_price="105000",
            )
            r4 = await client.post(
                MASTER_STATE_PATH, headers=auth, json=_state_payload(4, [btc_topup])
            )
            assert r4.status_code == 200
            await app.wait_master_deltas()
            assert fake.margin_adjust_log == [("copyc1", "BTCUSDT", D("100"), True, "LONG")]
            assert fake.extra_isolated_margins[("copyc1", "BTCUSDT:LONG")] == D("100")

            # 5. Hedge Mode Long + Short simultaneously on BTCUSDT
            btc_short = _pos(
                "BTCUSDT",
                "SHORT",
                "0.5",
                entry="100000",
                leverage=50,
                margin_usdt="1000",
                deposit_share="0.10000000",
                sl_price="101500",
                tp_price=None,
            )
            r5 = await client.post(
                MASTER_STATE_PATH, headers=auth, json=_state_payload(5, [btc_topup, btc_short])
            )
            assert r5.status_code == 200
            await app.wait_master_deltas()
            assert fake.positions[("copyc1", "BTCUSDT:LONG")] == D("0.175")
            assert fake.positions[("copyc1", "BTCUSDT:SHORT")] == D("-0.050")
            short_stops = _active_orders(fake, "copyc1", "BTCUSDT", PosSide.SHORT, "STOP_MARKET")
            assert len(short_stops) == 1 and short_stops[0].stop_price == D("101500")

            # 6. Scrolled viewport freeze (BTC LONG+SHORT off-screen) + visible dynamic CLUSDT open
            cl_long = _pos(
                "CLUSDT",
                "LONG",
                "500",
                entry="70",
                leverage=50,
                margin_usdt="700",
                deposit_share="0.07000000",
                sl_price=None,
                tp_price=None,
            )
            r6 = await client.post(
                MASTER_STATE_PATH,
                headers=auth,
                json=_state_payload(6, [cl_long], is_scrolled=True, position_count=3),
            )
            assert r6.status_code == 200
            assert r6.json()["active_positions"] == 3
            await app.wait_master_deltas()
            # Off-screen BTC legs MUST remain open (ZERO panic closes!)
            assert fake.positions[("copyc1", "BTCUSDT:LONG")] == D("0.175")
            assert fake.positions[("copyc1", "BTCUSDT:SHORT")] == D("-0.050")
            # Visible dynamic CLUSDT opened (70 USDT margin * 50x / 70 = 50.0 CL)
            assert fake.positions[("copyc1", "CLUSDT:LONG")] == D("50.0")
            assert app.bridge_source.state.is_scrolled is True
            assert app.bridge_source.state.visible_keys == frozenset(
                {PositionKey("CLUSDT", PosSide.LONG)}
            )

            # 7. Stale heartbeat timeout -> close-only (blocks new opens, allows closes)
            clock.advance(12.0)
            assert await app._check_bridge_health() is False
            assert app.ready is False
            assert app._master_entry_admitted() is False
            assert await app.settings.get_flag("degraded_reason") == "bridge-stale"

            h_stale = (await client.get(HEALTH_PATH, headers=auth)).json()
            assert h_stale["bridge_stale"] is True
            assert h_stale["has_initial_state"] is True

            # Simulate a reconcile attempt with a new XAUUSDT leg while stale -> MUST block open!
            stale_snapshot = app.bridge_source.state.snapshot_copy()
            xau_key = PositionKey("XAUUSDT", PosSide.LONG)
            from copytradeaster.bridge.protocol import BridgePositionPayload
            from copytradeaster.bridge.source import _to_position_state

            xau_wire = _pos(
                "XAUUSDT",
                "LONG",
                "20",
                entry="2500",
                leverage=50,
                margin_usdt="1000",
                deposit_share="0.10000000",
            )
            _, xau_pos_state = _to_position_state(BridgePositionPayload.model_validate(xau_wire))
            stale_snapshot.positions[xau_key] = xau_pos_state
            await app.reconciler.reconcile(stale_snapshot, reason="stale-open-blocked")
            assert ("copyc1", "XAUUSDT:LONG") not in fake.positions

            # Heartbeat recovers bridge -> READY & entries_allowed=True again
            r_hb = await client.post(
                HEARTBEAT_PATH, headers=auth, json=_heartbeat_payload(6, active_positions=3)
            )
            assert r_hb.status_code == 200
            assert r_hb.json()["bridge_stale"] is False
            await app.wait_master_deltas()
            assert app.ready is True
            assert app._master_entry_admitted() is True
            assert await app.settings.get_flag("degraded_active") == "false"

            # After recovery, XAUUSDT open via master-state executes cleanly
            r7 = await client.post(
                MASTER_STATE_PATH,
                headers=auth,
                json=_state_payload(
                    7,
                    [btc_topup, btc_short, cl_long, xau_wire],
                    is_scrolled=False,
                ),
            )
            assert r7.status_code == 200
            await app.wait_master_deltas()
            assert fake.positions[("copyc1", "XAUUSDT:LONG")] == D("2.00")

            # 8. Full close of all legs
            r8 = await client.post(
                MASTER_STATE_PATH,
                headers=auth,
                json=_state_payload(8, [], is_scrolled=False),
            )
            assert r8.status_code == 200
            assert r8.json()["active_positions"] == 0
            await app.wait_master_deltas()

            assert fake.positions == {}
            assert await fake.open_orders("copyc1") == []
            assert await app.trades.all_open() == []

            # Authoritative reconcile sweep against bridge state emits 0 commands
            rep = await app.reconcile_follower("copyc1", reason="post-close-verify")
            assert rep.per_account == {"copyc1": 0}
    finally:
        await app.stop()
        assert app.bridge_server is not None and not app.bridge_server.is_running
        assert app._bridge_watchdog_task is None


async def test_signal_bridge_stale_still_allows_closes_without_new_opens(tmp_path: Path):
    """Explicit close-only proof: while bridge is stale, closing an existing leg succeeds
    while opening a new leg is blocked."""
    clock = _Clock()
    cfg = Settings(
        _env_file=None,
        encryption_key="cd" * 32,
        db_path=tmp_path / "stale_close.sqlite3",
        log_path=tmp_path / "logs" / "stale_close.log",
        position_mode="HEDGE",
        master_source="signal_bridge",
        sizing_mode="deposit_share",
        allow_naked_positions=True,
        allow_dynamic_symbols=True,
        symbol_whitelist=["BTCUSDT"],
        bridge_enabled=True,
        bridge_token=BRIDGE_TOKEN,
        bridge_stale_seconds=5,
        reconcile_interval_s=3600,
    )
    app = App(cfg, bridge_port=0, bridge_clock=clock)
    fake = FakeAster(fill_price=D("100000"))
    fake.deduct_used_margin = True
    fake.add_account("copyc1", D("1000"))
    fake.symbol_prices.update({"BTCUSDT": D("100000"), "CLUSDT": D("70")})
    fake.max_leverages.update({"BTCUSDT": 100, "CLUSDT": 50})
    fake.extra_symbols.update(
        {
            "BTCUSDT": btc_filters(),
            "CLUSDT": _sym_filters("CLUSDT", step="0.1", tick="0.01"),
        }
    )
    app.master_client = fake  # type: ignore[assignment]
    app._make_client = lambda: fake  # type: ignore[method-assign]

    await _seed_follower_without_master(app, "copyc1")
    await app.start()
    try:
        assert app.bridge_server is not None and app.bridge_source is not None
        auth = {"Authorization": f"Bearer {BRIDGE_TOKEN}"}
        async with httpx.AsyncClient(base_url=app.bridge_server.base_url, timeout=5.0) as client:
            btc_open = _pos(
                "BTCUSDT",
                "LONG",
                "1.0",
                entry="100000",
                leverage=50,
                margin_usdt="2000",
                deposit_share="0.20000000",
            )
            r1 = await client.post(
                MASTER_STATE_PATH, headers=auth, json=_state_payload(1, [btc_open])
            )
            assert r1.status_code == 200
            await app.wait_master_deltas()
            assert fake.positions[("copyc1", "BTCUSDT:LONG")] == D("0.100")

        # Bridge goes stale
        clock.advance(10.0)
        assert await app._check_bridge_health() is False
        assert app._master_entry_admitted() is False

        # Reconciling a state where BTC closed and CL wants to open -> BTC closes, CL blocked!
        from copytradeaster.bridge.protocol import BridgePositionPayload
        from copytradeaster.bridge.source import _to_position_state
        from copytradeaster.master.projector import MasterState

        cl_key, cl_pos = _to_position_state(
            BridgePositionPayload.model_validate(
                _pos(
                    "CLUSDT",
                    "LONG",
                    "50",
                    entry="70",
                    leverage=50,
                    margin_usdt="700",
                    deposit_share="0.07000000",
                )
            )
        )
        close_btc_open_cl = MasterState(
            available_usdt=D("9300"),
            equity_usdt=D("10000"),
            positions={cl_key: cl_pos},
        )
        await app.reconciler.reconcile(close_btc_open_cl, reason="stale-close-only-check")
        assert ("copyc1", "BTCUSDT:LONG") not in fake.positions
        assert ("copyc1", "CLUSDT:LONG") not in fake.positions
    finally:
        await app.stop()


async def test_signal_bridge_restart_does_not_panic_close_before_initial_state(tmp_path: Path):
    """If a follower holds an open position at restart, periodic sweeps and reconcile_follower
    MUST NOT close it before the first authoritative master-state arrives."""
    clock = _Clock()
    cfg = Settings(
        _env_file=None,
        encryption_key="ef" * 32,
        db_path=tmp_path / "restart_safe.sqlite3",
        log_path=tmp_path / "logs" / "restart_safe.log",
        position_mode="HEDGE",
        master_source="signal_bridge",
        sizing_mode="deposit_share",
        allow_naked_positions=True,
        allow_dynamic_symbols=True,
        symbol_whitelist=["BTCUSDT"],
        bridge_enabled=False,  # master_source=signal_bridge still boots bridge server
        bridge_token=BRIDGE_TOKEN,
        bridge_stale_seconds=10,
        reconcile_interval_s=1,
    )
    app = App(cfg, bridge_port=0, bridge_clock=clock)
    fake = FakeAster(fill_price=D("100000"))
    fake.deduct_used_margin = True
    fake.add_account("copyc1", D("1000"))
    fake.margin_types[("copyc1", "BTCUSDT")] = "ISOLATED"
    fake.symbol_leverages[("copyc1", "BTCUSDT")] = 50
    fake.positions[("copyc1", "BTCUSDT:LONG")] = D("0.100")
    fake.entry_prices[("copyc1", "BTCUSDT:LONG")] = D("100000")

    async def _forbid_rebuild(*_args, **_kwargs):
        raise AssertionError("projector.rebuild_full must not run in signal_bridge mode")

    app.projector.rebuild_full = _forbid_rebuild  # type: ignore[method-assign]
    app.master_client = fake  # type: ignore[assignment]
    app._make_client = lambda: fake  # type: ignore[method-assign]

    await _seed_follower_without_master(app, "copyc1")
    await app.start()
    try:
        assert app.bridge_server is not None and app.bridge_server.is_running
        assert app.ready is False
        rep = await app.reconcile_follower("copyc1", reason="pre-initial-state")
        assert rep.authoritative is False
        assert fake.positions[("copyc1", "BTCUSDT:LONG")] == D("0.100")
    finally:
        await app.stop()
        assert app.bridge_server is not None and not app.bridge_server.is_running


async def test_stage2_process_exposes_and_stops_signal_bridge_server(tmp_path: Path):
    """Stage2Process boots App(master_source='signal_bridge') cleanly without a master wallet
    and tears down SignalBridgeServer cleanly on shutdown."""
    from unittest.mock import AsyncMock

    from copytradeaster.application.engine import Stage2Process

    cfg = Settings(
        _env_file=None,
        encryption_key="fe" * 32,
        db_path=tmp_path / "stage2_bridge.sqlite3",
        log_path=tmp_path / "logs" / "stage2_bridge.log",
        position_mode="HEDGE",
        master_source="signal_bridge",
        sizing_mode="deposit_share",
        allow_naked_positions=True,
        allow_dynamic_symbols=True,
        bridge_enabled=True,
        bridge_token=BRIDGE_TOKEN,
        telegram_notifications_enabled=False,
        miniapp_enabled=False,
    )
    fake = FakeAster(fill_price=D("100000"))

    def _app_factory(settings: Settings, db, notifier) -> App:
        app = App(settings, db=db, notifier=notifier, bridge_port=0)
        app.master_client = fake  # type: ignore[assignment]
        app._make_client = lambda: fake  # type: ignore[method-assign]
        return app

    class _DummyTelegram:
        bot = object()

        async def run(self, stop_event, *, close_session: bool = False) -> None:
            del close_session
            stop_event.set()

        async def shutdown(self, *, close_session: bool = False) -> None:
            del close_session

        async def close_session(self) -> None:
            pass

    process = Stage2Process(
        cfg,
        app_factory=_app_factory,
        application_factory=lambda _app: object(),
        telegram_factory=lambda _cfg, _app: _DummyTelegram(),
        history_factory=lambda _app: AsyncMock(),
    )
    await process.start()
    try:
        assert process.bridge_server is not None
        assert process.bridge_server.is_running is True
        async with httpx.AsyncClient(
            base_url=process.bridge_server.base_url, timeout=5.0
        ) as client:
            resp = await client.get(
                HEALTH_PATH, headers={"Authorization": f"Bearer {BRIDGE_TOKEN}"}
            )
            assert resp.status_code == 200
            assert resp.json()["ok"] is True
    finally:
        server_ref = process.bridge_server
        await process.shutdown()
        assert process.bridge_server is None
        assert server_ref is not None and server_ref.is_running is False


async def test_signal_bridge_stage2_reentry_prompt_and_reconcile_guard_e2e_fake(tmp_path: Path):
    """Combined post-merge seam E2E over FakeAster:
    Stage2Process + App(signal_bridge + deposit_share + allow_naked + dynamic + reentry_prompt)
    + SignalBridgeServer + NotificationRouter(user_events_only=True) + UserApplicationService:
    1) Pre-initial-state reconcile_all() does not crash or falsely flatten an open leg.
    2) Own-SL fill keeps auto re-entry OFF and queues exactly one durable REENTRY_PROMPT
       with 2-button inline keyboard in outbox + reentry_prompts.
    3) UserApplicationService.confirm_reentry() clears the latch and immediately re-enters.
    4) Second own-SL fill (gen 1) -> skip_reentry() keeps follower flat across reconciles."""
    from unittest.mock import AsyncMock

    from copytradeaster.application.adapters import build_stage2_composition
    from copytradeaster.application.engine import Stage2Process
    from copytradeaster.notifications.worker import reentry_keyboard
    from copytradeaster.storage.repositories import TelegramUserRepo

    clock = _Clock()
    cfg = Settings(
        _env_file=None,
        encryption_key="bc" * 32,
        db_path=tmp_path / "stage2_reentry_bridge.sqlite3",
        log_path=tmp_path / "logs" / "stage2_reentry_bridge.log",
        position_mode="HEDGE",
        master_source="signal_bridge",
        sizing_mode="deposit_share",
        allow_naked_positions=True,
        allow_dynamic_symbols=True,
        symbol_whitelist=["BTCUSDT"],
        deposit_share_margin_cap=D("0.95"),
        margin_sync_min_delta_usdt=D("1.0"),
        bridge_enabled=True,
        bridge_token=BRIDGE_TOKEN,
        bridge_stale_seconds=15,
        reentry_prompt_enabled=True,
        telegram_notifications_enabled=True,
        miniapp_enabled=False,
        reconcile_interval_s=3600,
    )
    fake = FakeAster(fill_price=D("100000"))
    fake.deduct_used_margin = True
    fake.add_account("copyc1", D("1000"))
    fake.symbol_prices["BTCUSDT"] = D("100000")
    fake.max_leverages["BTCUSDT"] = 100
    # Pre-seed an open position BEFORE initial bridge state arrives to verify pre-initial guard.
    fake.margin_types[("copyc1", "BTCUSDT")] = "ISOLATED"
    fake.symbol_leverages[("copyc1", "BTCUSDT")] = 50
    fake.positions[("copyc1", "BTCUSDT:LONG")] = D("0.050")
    fake.entry_prices[("copyc1", "BTCUSDT:LONG")] = D("100000")

    def _app_factory(settings: Settings, db, notifier) -> App:
        app = App(settings, db=db, notifier=notifier, bridge_port=0, bridge_clock=clock)
        app.master_client = fake  # type: ignore[assignment]
        app._make_client = lambda: fake  # type: ignore[method-assign]
        return app

    holder: dict[str, Any] = {}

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
    # Seed follower + linked Telegram user before starting Stage2Process.
    await process.db.connect()
    await process.db.migrate()
    signer = Account.from_key("0x" + "44" * 32)
    user = Account.from_key("0x" + "33" * 32)
    from copytradeaster.credentials.service import SqliteCredentials
    from copytradeaster.storage.repositories import SettingsRepo

    creds = SqliteCredentials(process.db, cfg.encryption_key_bytes(), trading_chain_id=714)
    await creds.import_identity(
        account_id="copyc1",
        user=user.address,
        signer_private_key_hex=signer.key.hex(),
        role="follower",
        label="copyc1",
    )
    await SettingsRepo(process.db).upsert_policy(
        RiskPolicy(
            risk_percent=D("0.01"),
            max_leverage=50,
            max_entry_deviation_pct=D("0.05"),
            enabled=True,
            allow_new_entries=True,
        ),
        "copyc1",
    )
    owner_tg_id = 777001
    await TelegramUserRepo(process.db).upsert(
        owner_tg_id,
        owner_tg_id,
        role="USER",
        account_id="copyc1",
        notifications_enabled=True,
        access_enabled=True,
    )

    await process.start()
    try:
        app = process.app
        assert app is not None
        assert app.bridge_server is not None and app.bridge_source is not None
        comp = holder["composition"]
        runtime = comp.runtime
        service = comp.application

        # 1. Pre-initial-state guard: reconcile_all() MUST NOT flatten pre-existing leg.
        assert app.bridge_source.has_initial_state is False
        assert await runtime.master_has_open_positions() is False
        assert await runtime.is_master_position_open("BTCUSDT", "LONG") is False
        await runtime.reconcile_all()
        assert fake.positions[("copyc1", "BTCUSDT:LONG")] == D("0.050")
        rep_pre = await app.reconcile_all(reason="pre-initial-check")
        assert rep_pre.authoritative is False
        assert fake.positions[("copyc1", "BTCUSDT:LONG")] == D("0.050")

        # Clear synthetic pre-seed so we test a clean episode open from flat.
        fake.positions.clear()
        fake.entry_prices.clear()

        auth = {"Authorization": f"Bearer {BRIDGE_TOKEN}"}
        async with httpx.AsyncClient(base_url=app.bridge_server.base_url, timeout=5.0) as client:
            btc_with_sl = _pos(
                "BTCUSDT",
                "LONG",
                "1.0",
                entry="100000",
                leverage=50,
                margin_usdt="2000",
                deposit_share="0.20000000",
                sl_price="98500",
                tp_price="105000",
            )
            r1 = await client.post(
                MASTER_STATE_PATH, headers=auth, json=_state_payload(1, [btc_with_sl])
            )
            assert r1.status_code == 200
            await app.wait_master_deltas()

        assert fake.positions[("copyc1", "BTCUSDT:LONG")] == D("0.100")
        assert await runtime.master_has_open_positions() is True
        assert await runtime.is_master_position_open("BTCUSDT", "LONG") is True
        stops = _active_orders(fake, "copyc1", "BTCUSDT", PosSide.LONG, "STOP_MARKET")
        assert len(stops) == 1 and stops[0].stop_price == D("98500")

        # 2. Trigger own protective SL fill while leader remains open.
        fake.trigger_stop_fill("copyc1")
        assert ("copyc1", "BTCUSDT:LONG") not in fake.positions

        await runtime.reconcile_all()
        # Automatic re-entry stays OFF.
        assert ("copyc1", "BTCUSDT:LONG") not in fake.positions

        pending = await app.reentry_prompts.pending_for_account("copyc1")
        assert len(pending) == 1
        prompt = pending[0]
        assert prompt.symbol == "BTCUSDT"
        assert prompt.pos_side == "LONG"
        assert prompt.cause == "SL"
        assert prompt.generation == 0
        assert prompt.telegram_user_id == owner_tg_id

        outbox_rows = await app.db.fetchall(
            "SELECT * FROM notification_outbox WHERE kind = 'REENTRY_PROMPT' ORDER BY id"
        )
        assert len(outbox_rows) == 1
        assert outbox_rows[0]["action"] == "reentry_prompt"
        assert outbox_rows[0]["trade_ref"] == prompt.token
        kb = reentry_keyboard(prompt.token)
        assert kb is not None
        buttons = [btn.text for row in kb.inline_keyboard for btn in row]
        assert buttons == ["🔄 Перезайти обратно", "⏭ Пропустить"]

        # Repeat reconcile_all() emits zero duplicates and stays flat.
        await runtime.reconcile_all()
        assert ("copyc1", "BTCUSDT:LONG") not in fake.positions
        assert (
            len(
                await app.db.fetchall(
                    "SELECT id FROM notification_outbox WHERE kind = 'REENTRY_PROMPT'"
                )
            )
            == 1
        )

        # 3. Operator confirms re-entry -> latch clears & follower immediately re-enters!
        decision = await service.confirm_reentry(owner_tg_id, prompt.token)
        assert decision.decision == "confirmed"
        assert decision.account_id == "copyc1"
        assert decision.symbol == "BTCUSDT"
        assert decision.pos_side == "LONG"
        assert fake.positions[("copyc1", "BTCUSDT:LONG")] == D("0.100")
        assert len(_active_orders(fake, "copyc1", "BTCUSDT", PosSide.LONG, "STOP_MARKET")) == 1

        # 4. Trigger a second SL fill on generation 1 -> skip_reentry keeps follower flat.
        fake.trigger_stop_fill("copyc1")
        assert ("copyc1", "BTCUSDT:LONG") not in fake.positions
        await runtime.reconcile_all()
        assert ("copyc1", "BTCUSDT:LONG") not in fake.positions

        pending2 = await app.reentry_prompts.pending_for_account("copyc1")
        assert len(pending2) == 1
        prompt2 = pending2[0]
        assert prompt2.generation == 1
        skip_dec = await service.skip_reentry(owner_tg_id, prompt2.token)
        assert skip_dec.decision == "skipped"
        await runtime.reconcile_all()
        assert ("copyc1", "BTCUSDT:LONG") not in fake.positions
    finally:
        await process.shutdown()
