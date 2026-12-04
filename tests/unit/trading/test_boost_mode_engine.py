"""Offline end-to-end tests for Boost Mode: 1:1 Deposit Share, no-SL, ADJUST_MARGIN,
dynamic symbols (CLUSDT/BZUSDT/XAUUSDT), Hedge Mode, and scrolled-viewport freeze."""

from __future__ import annotations

import asyncio
import json
from contextlib import asynccontextmanager
from decimal import Decimal as D
from types import SimpleNamespace

from copytradeaster.domain.models import (
    ActionKind,
    ExecutionAction,
    ExecutionPlan,
    PositionKey,
    PositionState,
    PosSide,
    ProtectiveOrder,
    RiskPolicy,
    Side,
    SkipReason,
    SymbolFilters,
    ZeroReason,
)
from copytradeaster.master.projector import MasterState
from copytradeaster.miniapp.live import MiniAppLiveRuntime
from copytradeaster.storage.database import Database
from copytradeaster.storage.repositories import (
    AccountRepo,
    CommandRepo,
    CopyTradeRepo,
    OrderLinkRepo,
    SettingsRepo,
    SyncBasisRepo,
)
from copytradeaster.trading.coordinator import Coordinator, FollowerRuntime
from copytradeaster.trading.executor import Executor, resolve_boot_unknowns
from copytradeaster.trading.leverage import LeverageManager
from copytradeaster.trading.reconciler import Reconciler, build_snapshot_scope
from copytradeaster.trading.registry import FollowerRegistry
from copytradeaster.trading.snapshots import FollowerSnapshotStore
from tests.integration.fake_aster import FakeAster, btc_filters


def _sym_filters(symbol: str, step: str = "0.01", tick: str = "0.01") -> SymbolFilters:
    return SymbolFilters(
        symbol=symbol,
        tick_size=D(tick),
        step_size=D(step),
        min_qty=D(step),
        max_qty=D("100000"),
        market_max_qty=D("50000"),
        min_notional=D("5"),
    )


def _master_pos(
    symbol: str,
    qty: str,
    *,
    entry: str,
    mark: str | None = None,
    leverage: int = 50,
    pos_side: PosSide = PosSide.BOTH,
    margin_type: str = "ISOLATED",
    isolated_margin: str | None = None,
    deposit_share: str | None = None,
    stop: str | None = None,
    tp: str | None = None,
) -> PositionState:
    key = PositionKey(symbol=symbol, pos_side=pos_side)
    mark_dec = D(mark if mark is not None else entry)
    qty_dec = D(qty)
    close_side = (
        Side.SELL
        if (pos_side == PosSide.LONG or (pos_side == PosSide.BOTH and qty_dec > 0))
        else Side.BUY
    )
    stop_order = (
        ProtectiveOrder(
            client_order_id=f"m-sl-{symbol}",
            order_id=1,
            type="STOP_MARKET",
            side=close_side,
            stop_price=D(stop),
            reduce_only=pos_side == PosSide.BOTH,
            close_position=True,
            working_type="MARK_PRICE",
        )
        if stop is not None
        else None
    )
    tp_order = (
        ProtectiveOrder(
            client_order_id=f"m-tp-{symbol}",
            order_id=2,
            type="TAKE_PROFIT_MARKET",
            side=close_side,
            stop_price=D(tp),
            reduce_only=pos_side == PosSide.BOTH,
            close_position=True,
            working_type="MARK_PRICE",
        )
        if tp is not None
        else None
    )
    return PositionState(
        key=key,
        qty=qty_dec,
        entry_price=D(entry),
        leverage=leverage,
        mark_price=mark_dec,
        liquidation_price=D("0"),
        stop=stop_order,
        take_profit=tp_order,
        margin_type=margin_type,
        isolated_margin=D(isolated_margin) if isolated_margin is not None else None,
        deposit_share=D(deposit_share) if deposit_share is not None else None,
    )


async def _build_boost_stack(
    tmp_path,
    *,
    balance: str = "1000",
    symbol_whitelist: list[str] | None = None,
    allow_dynamic_symbols: bool = True,
    allow_naked_positions: bool = True,
    max_total_risk_pct: D | None = D("0.01"),
    margin_cap: D = D("0.95"),
    min_margin_delta: D = D("1.0"),
):
    db = Database(tmp_path / "boost.sqlite3")
    await db.connect()
    await db.migrate()

    fake = FakeAster(fill_price=D("100000"))
    fake.deduct_used_margin = True
    fake.add_account("main", D("10000"))
    fake.add_account("copyc1", D(balance))
    fake.symbol_prices.update(
        {
            "BTCUSDT": D("100000"),
            "CLUSDT": D("70"),
            "BZUSDT": D("80"),
            "XAUUSDT": D("2500"),
        }
    )
    fake.max_leverages.update(
        {
            "BTCUSDT": 100,
            "CLUSDT": 50,
            "BZUSDT": 25,
            "XAUUSDT": 50,
        }
    )
    filters_map = {
        "BTCUSDT": btc_filters(),
        "CLUSDT": _sym_filters("CLUSDT", step="0.1", tick="0.01"),
        "BZUSDT": _sym_filters("BZUSDT", step="0.1", tick="0.01"),
        "XAUUSDT": _sym_filters("XAUUSDT", step="0.01", tick="0.1"),
    }
    fake.extra_symbols.update(filters_map)

    await AccountRepo(db).upsert("copyc1", "follower", "copyc1", "0xcopyc1")
    settings = SettingsRepo(db)
    await settings.upsert_policy(
        RiskPolicy(
            risk_percent=D("0.01"),
            max_leverage=20,
            max_entry_deviation_pct=D("0.05"),
        ),
        "copyc1",
    )
    commands = CommandRepo(db)
    trades = CopyTradeRepo(db)
    links = OrderLinkRepo(db)
    basis = SyncBasisRepo(db)
    snapshots = FollowerSnapshotStore()

    fr = FollowerRuntime(account_id="copyc1", client=fake, identity=None)
    registry = FollowerRegistry([fr])
    executor = Executor(lambda _aid: fake, commands, links, {}, settings=settings)

    bracket_calls: list[str] = []
    orig_bracket = fake.leverage_bracket

    async def tracked_bracket(account_id: str, symbol: str):
        bracket_calls.append(symbol)
        return await orig_bracket(account_id, symbol)

    fake.leverage_bracket = tracked_bracket  # type: ignore[method-assign]

    whitelist = symbol_whitelist if symbol_whitelist is not None else ["BTCUSDT"]
    leverage = LeverageManager(
        client_for=lambda _aid: fake,
        symbols=tuple(s for s in whitelist if s != "*"),
        accounts=lambda: ["copyc1"],
        catalog_account="main",
        pacing_s=0.0,
    )
    coordinator = Coordinator(
        followers=registry,
        settings=settings,
        executor=executor,
        trades=trades,
        links=links,
        filters_provider=lambda: filters_map,
        app_flags=settings,
        symbol_whitelist=whitelist,
        fee_buffer_pct=D("0.001"),
        working_type="MARK_PRICE",
        basis=basis,
        leverage=leverage,
        max_total_risk_pct=max_total_risk_pct,
        snapshot_observer=snapshots.publish,
        sizing_mode="deposit_share",
        allow_naked_positions=allow_naked_positions,
        allow_dynamic_symbols=allow_dynamic_symbols,
        deposit_share_margin_cap=margin_cap,
        margin_sync_min_delta_usdt=min_margin_delta,
    )
    reconciler = Reconciler(coordinator)
    return SimpleNamespace(
        db=db,
        fake=fake,
        settings=settings,
        commands=commands,
        trades=trades,
        links=links,
        basis=basis,
        snapshots=snapshots,
        leverage=leverage,
        executor=executor,
        coordinator=coordinator,
        reconciler=reconciler,
        bracket_calls=bracket_calls,
    )


async def test_deposit_share_equity_sizing_no_post_fill_shrink_and_multi_leg(tmp_path):
    """Proves 1:1 equity sizing: no post-fill shrink, second trade sizes off equity=1000
    (not available=750), and max_total_risk_pct does not suppress Boost trades."""
    stack = await _build_boost_stack(tmp_path, max_total_risk_pct=D("0.01"))
    try:
        btc = _master_pos(
            "BTCUSDT",
            "1.0",
            entry="100000",
            leverage=50,
            deposit_share="0.25",
            stop=None,
        )
        await stack.trades.open_trade("BTCUSDT", "BOTH", None, direction=1)
        m1 = MasterState(available_usdt=D("7500"), equity_usdt=D("10000"), positions={btc.key: btc})
        rep1 = await stack.reconciler.reconcile(m1, reason="open-btc")
        assert rep1.per_account["copyc1"] > 0

        # Follower opened 250 margin * 50x = 12500 notional -> 0.125 BTC (no SL!)
        assert stack.fake.positions[("copyc1", "BTCUSDT:BOTH")] == D("0.125")
        assert stack.fake.symbol_leverages[("copyc1", "BTCUSDT")] == 50
        assert stack.fake.margin_types[("copyc1", "BTCUSDT")] == "ISOLATED"
        assert await stack.fake.open_orders("copyc1") == []  # zero invented SL!

        # Re-reconcile after available dropped from 1000 -> 750: MUST emit 0 commands (no shrink!)
        bal = await stack.fake.balance("copyc1")
        assert bal[0].balance == D("1000")
        assert bal[0].available_balance == D("750")
        rep2 = await stack.reconciler.reconcile(m1, reason="steady-state")
        assert rep2.per_account["copyc1"] == 0
        assert stack.fake.positions[("copyc1", "BTCUSDT:BOTH")] == D("0.125")

        # Leader opens simultaneous 25% XAUUSDT trade: size off equity=1000 -> 250 margin
        # 250 * 50x / 2500 = 5.00 XAU (NOT 750 * 0.25 * 50 / 2500 = 3.75!)
        xau = _master_pos(
            "XAUUSDT",
            "50.0",
            entry="2500",
            leverage=50,
            isolated_margin="2500",  # fallback isolated_margin / master.equity_usdt = 0.25
            stop=None,
        )
        await stack.trades.open_trade("XAUUSDT", "BOTH", None, direction=1)
        m2 = MasterState(
            available_usdt=D("5000"),
            equity_usdt=D("10000"),
            positions={btc.key: btc, xau.key: xau},
        )
        rep3 = await stack.reconciler.reconcile(m2, reason="open-xau")
        assert rep3.per_account["copyc1"] > 0
        assert stack.fake.positions[("copyc1", "XAUUSDT:BOTH")] == D("5.00")
        assert stack.fake.positions[("copyc1", "BTCUSDT:BOTH")] == D("0.125")
    finally:
        await stack.db.close()


async def test_leverage_clamping_preserves_deposit_share_and_caches_dynamic_bracket(tmp_path):
    """BZUSDT 50x leader clamps to AsterDex 25x max, preserving exact 20% Deposit Share,
    and LeverageManager caches leverageBracket after a single lazy fetch."""
    stack = await _build_boost_stack(tmp_path)
    try:
        bz = _master_pos(
            "BZUSDT",
            "100",
            entry="80",
            leverage=50,
            deposit_share="0.20",
            stop=None,
        )
        await stack.trades.open_trade("BZUSDT", "BOTH", None, direction=1)
        ms = MasterState(available_usdt=D("8000"), equity_usdt=D("10000"), positions={bz.key: bz})
        await stack.reconciler.reconcile(ms, reason="open-bz")

        # 1000 * 0.20 = 200 USDT margin at clamped 25x = 5000 notional / 80 = 62.5 BZ
        assert stack.fake.symbol_leverages[("copyc1", "BZUSDT")] == 25
        assert stack.fake.positions[("copyc1", "BZUSDT:BOTH")] == D("62.5")
        assert stack.bracket_calls.count("BZUSDT") == 1

        # Second reconcile reuses cached bracket (zero extra leverageBracket calls)
        rep = await stack.reconciler.reconcile(ms, reason="steady-bz")
        assert rep.per_account["copyc1"] == 0
        assert stack.bracket_calls.count("BZUSDT") == 1
    finally:
        await stack.db.close()


async def test_allow_naked_positions_open_hold_attach_sl_and_remove_sl(tmp_path):
    """No-SL entry stays open through post-execution convergence, attaches SL/TP when
    leader adds them, and removes SL when leader cancels SL."""
    stack = await _build_boost_stack(tmp_path, allow_naked_positions=True)
    try:
        # 1. Open without SL
        btc = _master_pos("BTCUSDT", "1.0", entry="100000", leverage=50, deposit_share="0.20")
        await stack.trades.open_trade("BTCUSDT", "BOTH", None, direction=1)
        m1 = MasterState(available_usdt=D("8000"), equity_usdt=D("10000"), positions={btc.key: btc})
        await stack.reconciler.reconcile(m1, reason="open-naked")
        assert stack.fake.positions[("copyc1", "BTCUSDT:BOTH")] == D("0.100")
        assert await stack.fake.open_orders("copyc1") == []

        # 2. Leader attaches SL=98500 and TP=105000 -> follower places both normally
        btc_sl = _master_pos(
            "BTCUSDT",
            "1.0",
            entry="100000",
            leverage=50,
            deposit_share="0.20",
            stop="98500",
            tp="105000",
        )
        m2 = MasterState(
            available_usdt=D("8000"), equity_usdt=D("10000"), positions={btc_sl.key: btc_sl}
        )
        await stack.reconciler.reconcile(m2, reason="attach-sl-tp")
        orders = await stack.fake.open_orders("copyc1")
        by_type = {o.type: o.stop_price for o in orders}
        assert by_type == {"STOP_MARKET": D("98500"), "TAKE_PROFIT_MARKET": D("105000")}

        # 3. Leader removes SL -> follower cancels SL cleanly and holds position (no SAFETY_NAKED)
        btc_no_sl = _master_pos(
            "BTCUSDT",
            "1.0",
            entry="100000",
            leverage=50,
            deposit_share="0.20",
            stop=None,
            tp="105000",
        )
        m3 = MasterState(
            available_usdt=D("8000"), equity_usdt=D("10000"), positions={btc_no_sl.key: btc_no_sl}
        )
        await stack.reconciler.reconcile(m3, reason="remove-sl")
        assert stack.fake.positions[("copyc1", "BTCUSDT:BOTH")] == D("0.100")
        remaining_types = [o.type for o in await stack.fake.open_orders("copyc1")]
        assert remaining_types == ["TAKE_PROFIT_MARKET"]
    finally:
        await stack.db.close()


async def test_isolated_margin_topup_and_safe_reduction_end_to_end(tmp_path):
    """Unchanged size + higher Deposit Share emits ADJUST_MARGIN (+), updates FakeAster,
    persists durable journal row, converges to 0 actions, and supports safe margin reduction."""
    stack = await _build_boost_stack(tmp_path)
    try:
        # Open 25% BTCUSDT (250 USDT isolated margin)
        btc = _master_pos(
            "BTCUSDT",
            "1.0",
            entry="100000",
            leverage=50,
            pos_side=PosSide.LONG,
            deposit_share="0.25",
        )
        await stack.trades.open_trade("BTCUSDT", "LONG", None, direction=1)
        m1 = MasterState(available_usdt=D("7500"), equity_usdt=D("10000"), positions={btc.key: btc})
        await stack.reconciler.reconcile(m1, reason="open")
        assert stack.fake.positions[("copyc1", "BTCUSDT:LONG")] == D("0.125")

        # Leader tops up isolated margin (unchanged qty): share 0.25 -> 0.40 (+150 USDT)
        btc_topup = _master_pos(
            "BTCUSDT",
            "1.0",
            entry="100000",
            leverage=50,
            pos_side=PosSide.LONG,
            deposit_share="0.40",
        )
        m2 = MasterState(
            available_usdt=D("6000"), equity_usdt=D("10000"), positions={btc_topup.key: btc_topup}
        )
        rep_topup = await stack.reconciler.reconcile(m2, reason="margin-topup")
        assert rep_topup.per_account["copyc1"] == 1
        assert stack.fake.margin_adjust_log == [("copyc1", "BTCUSDT", D("150"), True, "LONG")]
        rows = await stack.fake.position_risk("copyc1", "BTCUSDT")
        assert rows[0].isolated_margin == D("400")

        # Journal recorded CONFIRMED ADJUST_MARGIN with recovery_context
        cmd_rows = await stack.commands.recent(limit=20)
        adjust_cmds = [r for r in cmd_rows if r["kind"] == ActionKind.ADJUST_MARGIN.value]
        assert len(adjust_cmds) == 1
        assert adjust_cmds[0]["status"] == "CONFIRMED"
        assert "pre_isolated_margin" in str(adjust_cmds[0]["recovery_context"])

        # Re-reconcile is 0-command idempotent
        rep_idle = await stack.reconciler.reconcile(m2, reason="after-topup")
        assert rep_idle.per_account["copyc1"] == 0

        # Leader removes margin cleanly back to 0.30 (-100 USDT, still above 250 initial margin)
        btc_reduce = _master_pos(
            "BTCUSDT",
            "1.0",
            entry="100000",
            leverage=50,
            pos_side=PosSide.LONG,
            deposit_share="0.30",
        )
        m3 = MasterState(
            available_usdt=D("7000"), equity_usdt=D("10000"), positions={btc_reduce.key: btc_reduce}
        )
        rep_red = await stack.reconciler.reconcile(m3, reason="margin-reduce")
        assert rep_red.per_account["copyc1"] == 1
        assert stack.fake.margin_adjust_log[-1] == ("copyc1", "BTCUSDT", D("100"), False, "LONG")
        rows = await stack.fake.position_risk("copyc1", "BTCUSDT")
        assert rows[0].isolated_margin == D("300")

        # Leader drops share to 0.10 (100 < 250 initial): clamps reduction at buffered floor
        # (250 initial + 2% = 5.00 + 12,500 * 0.001 fee_buffer = 12.50 -> 267.50) to prevent -4051
        btc_floor = _master_pos(
            "BTCUSDT",
            "1.0",
            entry="100000",
            leverage=50,
            pos_side=PosSide.LONG,
            deposit_share="0.10",
        )
        m4 = MasterState(
            available_usdt=D("9000"), equity_usdt=D("10000"), positions={btc_floor.key: btc_floor}
        )
        await stack.reconciler.reconcile(m4, reason="margin-floor")
        rows = await stack.fake.position_risk("copyc1", "BTCUSDT")
        assert rows[0].isolated_margin == D("267.50")
        rep_idle_floor = await stack.reconciler.reconcile(m4, reason="floor-idle")
        assert rep_idle_floor.per_account["copyc1"] == 0
    finally:
        await stack.db.close()


async def test_adjust_margin_timeout_and_boot_recovery(tmp_path):
    """Ambiguous ADJUST_MARGIN timeout resolves deterministically via pre/post isolatedMargin."""
    stack = await _build_boost_stack(tmp_path)
    try:
        btc = _master_pos("BTCUSDT", "1.0", entry="100000", leverage=50, deposit_share="0.25")
        await stack.trades.open_trade("BTCUSDT", "BOTH", None, direction=1)
        m1 = MasterState(available_usdt=D("7500"), equity_usdt=D("10000"), positions={btc.key: btc})
        await stack.reconciler.reconcile(m1, reason="open")

        # Inject timeout on ADJUST_MARGIN -> stays UNKNOWN, does NOT apply
        stack.fake.fail_next["copyc1"] = "timeout"
        action = ExecutionAction(
            kind=ActionKind.ADJUST_MARGIN,
            symbol="BTCUSDT",
            payload={"symbol": "BTCUSDT", "amount": "50", "type": "1"},
            client_order_id=None,
            replaces_client_order_id=None,
            priority=1,
            revision=1,
        )
        res = await stack.executor.submit(ExecutionPlan("copyc1", None, [action]))
        assert res[0].status == "UNKNOWN"

        # Case 1: margin unchanged -> boot recovery proves not applied -> FAILED
        report_not_applied = await resolve_boot_unknowns(
            lambda _aid: stack.fake, stack.commands, stack.links
        )
        assert report_not_applied.failed_not_found == 1
        assert report_not_applied.unresolved == 0

        # Case 2: simulate server applied margin before response dropped -> boot confirms
        stack.fake.fail_next["copyc1"] = "timeout"
        action2 = ExecutionAction(
            kind=ActionKind.ADJUST_MARGIN,
            symbol="BTCUSDT",
            payload={"symbol": "BTCUSDT", "amount": "50", "type": "1"},
            client_order_id=None,
            replaces_client_order_id=None,
            priority=1,
            revision=2,
        )
        res2 = await stack.executor.submit(ExecutionPlan("copyc1", None, [action2]))
        assert res2[0].status == "UNKNOWN"
        stack.fake.extra_isolated_margins[("copyc1", "BTCUSDT:BOTH")] = D("50")
        report_confirmed = await resolve_boot_unknowns(
            lambda _aid: stack.fake, stack.commands, stack.links
        )
        assert report_confirmed.confirmed == 1
        assert report_confirmed.unresolved == 0
    finally:
        await stack.db.close()


async def test_dynamic_symbols_hedge_mode_and_scale_in_partial_reduce(tmp_path):
    """Wildcard '*' whitelist allows dynamic CLUSDT/BZUSDT/XAUUSDT in Hedge Mode, skips
    unlisted symbols safely, and supports scale-in + proportional partial close."""
    stack = await _build_boost_stack(tmp_path, symbol_whitelist=["*"], allow_dynamic_symbols=False)
    try:
        cl_long = _master_pos(
            "CLUSDT", "100", entry="70", leverage=20, pos_side=PosSide.LONG, deposit_share="0.14"
        )
        cl_short = _master_pos(
            "CLUSDT", "50", entry="70", leverage=20, pos_side=PosSide.SHORT, deposit_share="0.07"
        )
        unlisted = _master_pos(
            "NOTONASTERUSDT",
            "10",
            entry="10",
            leverage=10,
            pos_side=PosSide.LONG,
            deposit_share="0.10",
        )
        await stack.trades.open_trade("CLUSDT", "LONG", None, direction=1)
        await stack.trades.open_trade("CLUSDT", "SHORT", None, direction=-1)
        m1 = MasterState(
            available_usdt=D("7900"),
            equity_usdt=D("10000"),
            positions={cl_long.key: cl_long, cl_short.key: cl_short, unlisted.key: unlisted},
        )
        await stack.reconciler.reconcile(m1, reason="open-hedge-dynamic")
        # LONG: 1000 * 0.14 * 20 / 70 = 40.0 CL; SHORT: 1000 * 0.07 * 20 / 70 = -20.0 CL
        assert stack.fake.positions[("copyc1", "CLUSDT:LONG")] == D("40.0")
        assert stack.fake.positions[("copyc1", "CLUSDT:SHORT")] == D("-20.0")
        assert ("copyc1", "NOTONASTERUSDT:LONG") not in stack.fake.positions

        # Scale-in on CLUSDT LONG: master grows 100 -> 150, deposit_share 0.14 -> 0.21
        # Also verify HEDGE SHORT leg (with positive unsigned master qty + SL above mark) stays open
        cl_short_with_sl = _master_pos(
            "CLUSDT",
            "50",
            entry="70",
            leverage=20,
            pos_side=PosSide.SHORT,
            deposit_share="0.07",
            stop="73",
        )
        cl_long_grow = _master_pos(
            "CLUSDT", "150", entry="70", leverage=20, pos_side=PosSide.LONG, deposit_share="0.21"
        )
        m2 = MasterState(
            available_usdt=D("7200"),
            equity_usdt=D("10000"),
            positions={cl_long_grow.key: cl_long_grow, cl_short_with_sl.key: cl_short_with_sl},
        )
        await stack.reconciler.reconcile(m2, reason="scale-in")
        assert stack.fake.positions[("copyc1", "CLUSDT:LONG")] == D("60.0")
        assert stack.fake.positions[("copyc1", "CLUSDT:SHORT")] == D("-20.0")
        short_stops = [
            o
            for o in await stack.fake.open_orders("copyc1", symbol="CLUSDT")
            if o.position_side == PosSide.SHORT and o.type == "STOP_MARKET"
        ]
        assert len(short_stops) == 1 and short_stops[0].stop_price == D("73")

        # Partial close on CLUSDT LONG: master halves 150 -> 75 -> follower reduces 60.0 -> 30.0
        cl_long_reduce = _master_pos(
            "CLUSDT", "75", entry="70", leverage=20, pos_side=PosSide.LONG, deposit_share="0.105"
        )
        m3 = MasterState(
            available_usdt=D("8250"),
            equity_usdt=D("10000"),
            positions={cl_long_reduce.key: cl_long_reduce, cl_short_with_sl.key: cl_short_with_sl},
        )
        await stack.reconciler.reconcile(m3, reason="partial-reduce")
        assert stack.fake.positions[("copyc1", "CLUSDT:LONG")] == D("30.0")
        assert stack.fake.positions[("copyc1", "CLUSDT:SHORT")] == D("-20.0")
    finally:
        await stack.db.close()


async def test_scrolled_viewport_freezes_unseen_legs_while_opening_visible_new_leg(tmp_path):
    """When master.is_scrolled=True, absent unseen positions NEVER emit MASTER_CLOSED,
    while visible new opens proceed immediately; unscrolling closes truly absent legs."""
    stack = await _build_boost_stack(tmp_path)
    try:
        btc = _master_pos("BTCUSDT", "1.0", entry="100000", leverage=50, deposit_share="0.20")
        cl = _master_pos("CLUSDT", "100", entry="70", leverage=20, deposit_share="0.14")
        await stack.trades.open_trade("BTCUSDT", "BOTH", None, direction=1)
        await stack.trades.open_trade("CLUSDT", "BOTH", None, direction=1)
        m_full = MasterState(
            available_usdt=D("6600"),
            equity_usdt=D("10000"),
            positions={btc.key: btc, cl.key: cl},
            is_scrolled=False,
        )
        await stack.reconciler.reconcile(m_full, reason="initial-two-legs")
        assert stack.fake.positions[("copyc1", "BTCUSDT:BOTH")] == D("0.100")
        assert stack.fake.positions[("copyc1", "CLUSDT:BOTH")] == D("40.0")

        # Scrolled viewport: BTC/CL scrolled off-screen, XAU is visible & newly opened
        xau = _master_pos("XAUUSDT", "10", entry="2500", leverage=20, deposit_share="0.20")
        await stack.trades.open_trade("XAUUSDT", "BOTH", None, direction=1)
        m_scrolled = MasterState(
            available_usdt=D("4600"),
            equity_usdt=D("10000"),
            positions={xau.key: xau},
            is_scrolled=True,
            visible_keys=frozenset({xau.key}),
        )
        targets, _ = await stack.coordinator.targets_for(
            "copyc1",
            m_scrolled,
            await stack.coordinator.snapshot_follower(stack.coordinator.followers[0]),
            await stack.settings.get_policy("copyc1"),
            client=stack.fake,
        )
        assert all(t.zero_reason != ZeroReason.MASTER_CLOSED for t in targets)

        await stack.reconciler.reconcile(m_scrolled, reason="scrolled-open-xau")
        # Unseen BTCUSDT and CLUSDT remain untouched; visible XAUUSDT opened!
        assert stack.fake.positions[("copyc1", "BTCUSDT:BOTH")] == D("0.100")
        assert stack.fake.positions[("copyc1", "CLUSDT:BOTH")] == D("40.0")
        assert stack.fake.positions[("copyc1", "XAUUSDT:BOTH")] == D("1.60")

        # Unscrolled snapshot without CLUSDT closes CLUSDT normally
        m_unscrolled = MasterState(
            available_usdt=D("6000"),
            equity_usdt=D("10000"),
            positions={btc.key: btc, xau.key: xau},
            is_scrolled=False,
        )
        await stack.reconciler.reconcile(m_unscrolled, reason="unscrolled-close-cl")
        assert ("copyc1", "CLUSDT:BOTH") not in stack.fake.positions
        assert stack.fake.positions[("copyc1", "BTCUSDT:BOTH")] == D("0.100")
        assert stack.fake.positions[("copyc1", "XAUUSDT:BOTH")] == D("1.60")
    finally:
        await stack.db.close()


async def test_dynamic_mark_price_stream_and_snapshot_scope_expansion():
    """build_snapshot_scope, MiniAppLiveRuntime._quote_symbols, and MarkPriceCoordinator
    dynamically include active master/follower symbols and filter out '*'."""
    scope = build_snapshot_scope(
        whitelist=["*"],
        master_symbols=["CLUSDT"],
        episode_symbols=["BZUSDT"],
        follower_symbols=["XAUUSDT"],
    )
    assert scope == {"CLUSDT", "BZUSDT", "XAUUSDT"}

    store = FollowerSnapshotStore()
    xau_key = PositionKey("XAUUSDT", PosSide.LONG)
    store.publish(
        SimpleNamespace(
            account_id="copyc1",
            positions={xau_key: _master_pos("XAUUSDT", "1", entry="2500", pos_side=PosSide.LONG)},
        )  # type: ignore[arg-type]
    )
    assert store.active_symbols() == {"XAUUSDT"}

    cl_key = PositionKey("CLUSDT", PosSide.LONG)
    live = object.__new__(MiniAppLiveRuntime)
    live.app = SimpleNamespace(
        cfg=SimpleNamespace(symbol_whitelist=["*", "BTCUSDT"]),
        projector=SimpleNamespace(
            state=MasterState(
                positions={cl_key: _master_pos("CLUSDT", "5", entry="70", pos_side=PosSide.LONG)}
            )
        ),
        follower_snapshots=store,
    )
    assert live._quote_symbols() == ["BTCUSDT", "CLUSDT", "XAUUSDT"]

    # MiniAppLiveRuntime._run_market_stream dynamically sends a second SUBSCRIBE
    # when CLUSDT is added live
    sent_frames: list[dict] = []
    symbols_box = [["BTCUSDT"]]
    stop = asyncio.Event()
    received_marks: list[dict[str, D]] = []

    class DynamicWs:
        def __init__(self) -> None:
            self._idx = 0
            self._frames = [
                json.dumps({"s": "BTCUSDT", "p": "100000"}),
                json.dumps({"s": "CLUSDT", "p": "71.5"}),
            ]

        async def send(self, raw: str) -> None:
            sent_frames.append(json.loads(raw))

        async def recv(self) -> str:
            if self._idx == 1:
                symbols_box[0] = ["BTCUSDT", "CLUSDT"]
            if self._idx >= len(self._frames):
                stop.set()
                await asyncio.sleep(0.05)
                return "{}"
            frame = self._frames[self._idx]
            self._idx += 1
            if self._idx == 1:
                symbols_box[0] = ["BTCUSDT", "CLUSDT"]
            return frame

    @asynccontextmanager
    async def ws_factory(_url: str):
        yield DynamicWs()

    live_dyn = object.__new__(MiniAppLiveRuntime)
    live_dyn._stop = stop
    live_dyn._market_ws_factory = ws_factory
    live_dyn._init_quote_state()
    live_dyn.app = SimpleNamespace(
        cfg=SimpleNamespace(ws_user_base="wss://fstream.test/ws", symbol_whitelist=[]),
        projector=SimpleNamespace(state=MasterState()),
        follower_snapshots=SimpleNamespace(apply_mark_prices=received_marks.append),
    )
    live_dyn._quote_symbols = lambda: list(symbols_box[0])
    live_dyn._publish_all_health = lambda: None
    live_dyn._timing = lambda name: {
        "LIVE_MARK_ACK_TIMEOUT_S": 2.0,
        "MARK_FALLBACK_INTERVAL_S": 0.1,
        "MARK_RENDER_CADENCE_S": 0.0,
        "MARKET_BACKOFF_INITIAL_S": 0.05,
        "MARKET_BACKOFF_MAX_S": 0.1,
        "MARK_FRAME_FRESH_S": 5.0,
        "MARK_FALLBACK_FRESH_S": 12.0,
    }[name]
    await live_dyn._run_market_stream()
    assert sent_frames[0]["params"] == ["btcusdt@markPrice@1s"]
    assert any("clusdt@markPrice@1s" in frame["params"] for frame in sent_frames[1:])
    merged = {k: v for batch in received_marks for k, v in batch.items()}
    assert merged["BTCUSDT"] == D("100000")
    assert merged["CLUSDT"] == D("71.5")


async def test_multi_leg_batch_enforces_total_margin_cap_and_opt_in_naked_guard(tmp_path):
    """Simultaneous entries exceeding 95% total margin cap safely clamp the second leg;
    with allow_naked_positions=False, missing SL still skips with SkipReason.NO_STOP."""
    stack = await _build_boost_stack(tmp_path, allow_naked_positions=True, margin_cap=D("0.95"))
    try:
        btc = _master_pos("BTCUSDT", "1.0", entry="100000", leverage=50, deposit_share="0.60")
        xau = _master_pos("XAUUSDT", "10.0", entry="2500", leverage=50, deposit_share="0.60")
        await stack.trades.open_trade("BTCUSDT", "BOTH", None, direction=1)
        await stack.trades.open_trade("XAUUSDT", "BOTH", None, direction=1)
        ms = MasterState(
            available_usdt=D("1000"),
            equity_usdt=D("10000"),
            positions={btc.key: btc, xau.key: xau},
        )
        await stack.reconciler.reconcile(ms, reason="batch-cap")
        # Sorted order: BTCUSDT takes 600 margin (0.300 BTC), XAUUSDT caps to 350 margin (7.00 XAU)
        assert stack.fake.positions[("copyc1", "BTCUSDT:BOTH")] == D("0.300")
        assert stack.fake.positions[("copyc1", "XAUUSDT:BOTH")] == D("7.00")
    finally:
        await stack.db.close()

    guarded = await _build_boost_stack(tmp_path / "strict", allow_naked_positions=False)
    try:
        btc_naked = _master_pos(
            "BTCUSDT", "1.0", entry="100000", leverage=50, deposit_share="0.25", stop=None
        )
        ms_naked = MasterState(
            available_usdt=D("7500"), equity_usdt=D("10000"), positions={btc_naked.key: btc_naked}
        )
        targets, skips = await guarded.coordinator.targets_for(
            "copyc1",
            ms_naked,
            await guarded.coordinator.snapshot_follower(guarded.coordinator.followers[0]),
            await guarded.settings.get_policy("copyc1"),
            client=guarded.fake,
        )
        assert targets == []
        assert [s.reason for s in skips] == [SkipReason.NO_STOP]
    finally:
        await guarded.db.close()


async def test_isolated_wallet_ignores_upnl_swings_and_boot_recovery_uses_wallet(tmp_path):
    """Regression #1: isolatedMargin = isolatedWallet + uPnL must NOT trigger ADJUST_MARGIN
    churn, -4051 profit withdrawals, or false-CONFIRMED boot recovery on uPnL swings."""
    stack = await _build_boost_stack(tmp_path)
    try:
        btc = _master_pos(
            "BTCUSDT",
            "1.25",
            entry="100000",
            leverage=50,
            isolated_margin="2500",
            deposit_share="0.25",
        )
        await stack.trades.open_trade("BTCUSDT", "BOTH", None, direction=1)
        ms = MasterState(available_usdt=D("7500"), equity_usdt=D("10000"), positions={btc.key: btc})
        await stack.reconciler.reconcile(ms, reason="open")
        assert stack.fake.positions[("copyc1", "BTCUSDT:BOTH")] == D("0.125")

        # +200 positive uPnL inflates isolatedMargin to 450 while isolatedWallet remains 250.
        stack.fake.unrealized_profits[("copyc1", "BTCUSDT:BOTH")] = D("200")
        rows = await stack.fake.position_risk("copyc1", "BTCUSDT")
        assert rows[0].isolated_wallet == D("250")
        assert rows[0].isolated_margin == D("450")
        rep_up = await stack.reconciler.reconcile(ms, reason="upnl-profit")
        assert rep_up.per_account["copyc1"] == 0
        assert stack.fake.margin_adjust_log == []

        # -100 negative uPnL shrinks isolatedMargin to 150 while isolatedWallet remains 250.
        stack.fake.unrealized_profits[("copyc1", "BTCUSDT:BOTH")] = D("-100")
        rep_dn = await stack.reconciler.reconcile(ms, reason="upnl-loss")
        assert rep_dn.per_account["copyc1"] == 0
        assert stack.fake.margin_adjust_log == []

        # Timeout on ADJUST_MARGIN +50: uPnL swings +120 during timeout while wallet stays 250.
        # Boot recovery MUST prove not_applied (FAILED), NOT falsely confirm off isolatedMargin!
        stack.fake.unrealized_profits[("copyc1", "BTCUSDT:BOTH")] = D("0")
        stack.fake.fail_next["copyc1"] = "timeout"
        action = ExecutionAction(
            kind=ActionKind.ADJUST_MARGIN,
            symbol="BTCUSDT",
            payload={"symbol": "BTCUSDT", "amount": "50", "type": "1"},
            client_order_id=None,
            replaces_client_order_id=None,
            priority=1,
            revision=10,
        )
        res = await stack.executor.submit(ExecutionPlan("copyc1", None, [action]))
        assert res[0].status == "UNKNOWN"
        stack.fake.unrealized_profits[("copyc1", "BTCUSDT:BOTH")] = D("120")
        rep_not_applied = await resolve_boot_unknowns(
            lambda _aid: stack.fake, stack.commands, stack.links
        )
        assert rep_not_applied.failed_not_found == 1
        assert rep_not_applied.confirmed == 0

        # Now server actually applied +50 to isolatedWallet (300) while uPnL dropped -80
        # (isolatedMargin=220 < 250): boot recovery MUST still CONFIRM via isolatedWallet!
        stack.fake.unrealized_profits[("copyc1", "BTCUSDT:BOTH")] = D("0")
        stack.fake.fail_next["copyc1"] = "timeout"
        action2 = ExecutionAction(
            kind=ActionKind.ADJUST_MARGIN,
            symbol="BTCUSDT",
            payload={"symbol": "BTCUSDT", "amount": "50", "type": "1"},
            client_order_id=None,
            replaces_client_order_id=None,
            priority=1,
            revision=11,
        )
        res2 = await stack.executor.submit(ExecutionPlan("copyc1", None, [action2]))
        assert res2[0].status == "UNKNOWN"
        stack.fake.extra_isolated_margins[("copyc1", "BTCUSDT:BOTH")] = D("50")
        stack.fake.unrealized_profits[("copyc1", "BTCUSDT:BOTH")] = D("-80")
        rep_confirmed = await resolve_boot_unknowns(
            lambda _aid: stack.fake, stack.commands, stack.links
        )
        assert rep_confirmed.confirmed == 1
        assert rep_confirmed.unresolved == 0
    finally:
        await stack.db.close()


async def test_zero_command_invariant_on_step_rounding_and_clamped_leverage_pnl_drift(tmp_path):
    """Regression #2: step-size rounding (BTC @ 60k, step=0.01) and clamped-leverage PnL
    oscillations (BZUSDT 50x->25x, -2% dip & bounce) emit 0 ADJUST_MARGIN commands,
    while a genuine leader margin top-up still mirrors 1:1."""
    stack = await _build_boost_stack(tmp_path)
    try:
        # Part A: step-size rounding (BTC @ 60000, step=0.01 -> 0.20 BTC = 240 wallet vs 250 target)
        stack.fake.symbol_prices["BTCUSDT"] = D("60000")
        stack.coordinator._filters_provider = lambda: {
            "BTCUSDT": _sym_filters("BTCUSDT", step="0.01", tick="0.1"),
            "BZUSDT": _sym_filters("BZUSDT", step="0.1", tick="0.01"),
        }
        btc_round = _master_pos(
            "BTCUSDT",
            "2.08",
            entry="60000",
            leverage=50,
            deposit_share="0.25",
        )
        await stack.trades.open_trade("BTCUSDT", "BOTH", None, direction=1)
        m_round = MasterState(
            available_usdt=D("7500"), equity_usdt=D("10000"), positions={btc_round.key: btc_round}
        )
        await stack.reconciler.reconcile(m_round, reason="open-rounded")
        assert stack.fake.positions[("copyc1", "BTCUSDT:BOTH")] == D("0.20")
        # 2nd and 3rd reconciles on the EXACT same MasterState MUST emit 0 commands!
        assert (await stack.reconciler.reconcile(m_round, reason="steady-1")).per_account[
            "copyc1"
        ] == 0
        assert (await stack.reconciler.reconcile(m_round, reason="steady-2")).per_account[
            "copyc1"
        ] == 0
        assert stack.fake.margin_adjust_log == []

        # Close BTC so BZUSDT starts cleanly at 1000 equity
        m_flat = MasterState(available_usdt=D("10000"), equity_usdt=D("10000"), positions={})
        await stack.reconciler.reconcile(m_flat, reason="close-btc")

        # Part B: clamped leverage BZUSDT (leader 50x margin=2000 on 10k; follower 25x wallet=200)
        bz_open = _master_pos(
            "BZUSDT",
            "1250",
            entry="80",
            mark="80",
            leverage=50,
            isolated_margin="2000",
            deposit_share="0.20",
        )
        await stack.trades.open_trade("BZUSDT", "BOTH", None, direction=1)
        m_bz_open = MasterState(
            available_usdt=D("8000"), equity_usdt=D("10000"), positions={bz_open.key: bz_open}
        )
        await stack.reconciler.reconcile(m_bz_open, reason="open-bz")
        assert stack.fake.positions[("copyc1", "BZUSDT:BOTH")] == D("62.5")
        assert stack.fake.symbol_leverages[("copyc1", "BZUSDT")] == 25

        # -2% dip: leader equity 10k->8k (share drifts 0.20->0.25) while leader wallet stays 2000;
        # follower (25x) uPnL = -100 (equity 900). MUST emit 0 ADJUST_MARGIN commands!
        stack.fake.symbol_prices["BZUSDT"] = D("78.4")
        stack.fake.unrealized_profits[("copyc1", "BZUSDT:BOTH")] = D("-100")
        bz_dip = _master_pos(
            "BZUSDT",
            "1250",
            entry="80",
            mark="78.4",
            leverage=50,
            isolated_margin="2000",
            deposit_share="0.25",
        )
        m_bz_dip = MasterState(
            available_usdt=D("6000"), equity_usdt=D("8000"), positions={bz_dip.key: bz_dip}
        )
        assert (await stack.reconciler.reconcile(m_bz_dip, reason="bz-dip")).per_account[
            "copyc1"
        ] == 0

        # Bounce back to 80 (share returns 0.25->0.20): MUST emit 0 commands!
        stack.fake.symbol_prices["BZUSDT"] = D("80")
        stack.fake.unrealized_profits[("copyc1", "BZUSDT:BOTH")] = D("0")
        assert (await stack.reconciler.reconcile(m_bz_open, reason="bz-bounce")).per_account[
            "copyc1"
        ] == 0
        assert stack.fake.margin_adjust_log == []

        # Genuine leader top-up 2000 -> 3000 (1.5x base) mirrors +100 once and stays 0 on next dip
        bz_topup = _master_pos(
            "BZUSDT",
            "1250",
            entry="80",
            mark="80",
            leverage=50,
            isolated_margin="3000",
            deposit_share="0.30",
        )
        m_bz_topup = MasterState(
            available_usdt=D("7000"), equity_usdt=D("10000"), positions={bz_topup.key: bz_topup}
        )
        rep_topup = await stack.reconciler.reconcile(m_bz_topup, reason="bz-real-topup")
        assert rep_topup.per_account["copyc1"] == 1
        assert stack.fake.margin_adjust_log == [("copyc1", "BZUSDT", D("100"), True, None)]
        # Subsequent pump/dip with unchanged 3000 leader wallet stays 0 commands
        stack.fake.unrealized_profits[("copyc1", "BZUSDT:BOTH")] = D("500")
        bz_topup_pump = _master_pos(
            "BZUSDT",
            "1250",
            entry="80",
            mark="88",
            leverage=50,
            isolated_margin="3000",
            deposit_share="0.15",
        )
        m_bz_pump = MasterState(
            available_usdt=D("17000"),
            equity_usdt=D("20000"),
            positions={bz_topup_pump.key: bz_topup_pump},
        )
        assert (
            await stack.reconciler.reconcile(m_bz_pump, reason="bz-post-topup-pump")
        ).per_account["copyc1"] == 0
    finally:
        await stack.db.close()


async def test_scale_in_after_topup_and_price_drop_never_oversizes(tmp_path):
    """Regression #3 E2E: scale-in after margin top-up sizes strictly from incremental margin
    (no +70% explosion), and price-drop scale-in with available=0 skips cleanly."""
    stack = await _build_boost_stack(tmp_path)
    try:
        btc = _master_pos("BTCUSDT", "1.25", entry="100000", leverage=50, deposit_share="0.25")
        await stack.trades.open_trade("BTCUSDT", "BOTH", None, direction=1)
        m1 = MasterState(available_usdt=D("7500"), equity_usdt=D("10000"), positions={btc.key: btc})
        await stack.reconciler.reconcile(m1, reason="open")
        assert stack.fake.positions[("copyc1", "BTCUSDT:BOTH")] == D("0.125")

        # Top up isolated margin to 400 and leave only 50 available (simulate other open margin)
        stack.fake.extra_isolated_margins[("copyc1", "BTCUSDT:BOTH")] = D("150")
        stack.fake.balances["copyc1"] = D("450")  # wallet 400 + avail 50
        # Override equity=1000, available=50 via direct targets_for check AND FakeAster scale-in
        btc_grow = _master_pos(
            "BTCUSDT", "1.375", entry="100000", leverage=50, deposit_share="0.425"
        )
        m_grow = MasterState(
            available_usdt=D("5750"), equity_usdt=D("10000"), positions={btc_grow.key: btc_grow}
        )
        snap = await stack.coordinator.snapshot_follower(stack.coordinator.followers[0])
        snap.equity_usdt = D("1000")
        snap.available_usdt = D("50")
        targets, skips = await stack.coordinator.targets_for(
            "copyc1",
            m_grow,
            snap,
            await stack.settings.get_policy("copyc1"),
            client=stack.fake,
        )
        assert skips == []
        # Strictly incremental: +25 margin * 50 / 100000 = +0.012 -> 0.137 (NOT 0.212!)
        assert targets[0].qty == D("0.137")

        # Price drop 100k -> 90k with available=0: MUST skip with INSUFFICIENT_MARGIN, keep 0.125
        btc_drop = _master_pos(
            "BTCUSDT", "1.5", entry="100000", mark="90000", leverage=50, deposit_share="0.30"
        )
        m_drop = MasterState(
            available_usdt=D("7000"), equity_usdt=D("10000"), positions={btc_drop.key: btc_drop}
        )
        snap.available_usdt = D("0")
        snap.positions[btc.key].isolated_wallet = D("250")
        targets_drop, skips_drop = await stack.coordinator.targets_for(
            "copyc1",
            m_drop,
            snap,
            await stack.settings.get_policy("copyc1"),
            client=stack.fake,
        )
        assert targets_drop[0].qty == D("0.125")
        assert targets_drop[0].preserve_master_ref is True
        assert [s.reason for s in skips_drop] == [SkipReason.INSUFFICIENT_MARGIN]
    finally:
        await stack.db.close()


async def test_adjust_margin_paused_gate_and_missing_pre_margin_fail_closed(tmp_path):
    """Regression #4: (a) allow_new_entries=false blocks ADJUST_MARGIN (+);
    (b) missing/flat pre-send position_risk fails closed without sending modify_position_margin."""
    stack = await _build_boost_stack(tmp_path)
    try:
        btc = _master_pos("BTCUSDT", "1.25", entry="100000", leverage=50, deposit_share="0.25")
        await stack.trades.open_trade("BTCUSDT", "BOTH", None, direction=1)
        m1 = MasterState(available_usdt=D("7500"), equity_usdt=D("10000"), positions={btc.key: btc})
        await stack.reconciler.reconcile(m1, reason="open")
        assert stack.fake.positions[("copyc1", "BTCUSDT:BOTH")] == D("0.125")

        # Pause entries -> leader top-up MUST NOT commit new capital via ADJUST_MARGIN (+)
        await stack.settings.set_flag("allow_new_entries", "false")
        btc_topup = _master_pos(
            "BTCUSDT", "1.25", entry="100000", leverage=50, deposit_share="0.45"
        )
        m_topup = MasterState(
            available_usdt=D("5500"), equity_usdt=D("10000"), positions={btc_topup.key: btc_topup}
        )
        rep_paused = await stack.reconciler.reconcile(m_topup, reason="paused-topup")
        assert rep_paused.per_account["copyc1"] == 0
        assert stack.fake.margin_adjust_log == []

        # Missing open position row before ADJUST_MARGIN -> Executor MUST fail closed before send
        stack.fake.positions.clear()
        action = ExecutionAction(
            kind=ActionKind.ADJUST_MARGIN,
            symbol="BTCUSDT",
            payload={"symbol": "BTCUSDT", "amount": "50", "type": "1"},
            client_order_id=None,
            replaces_client_order_id=None,
            priority=1,
            revision=99,
        )
        results = await stack.executor.submit(ExecutionPlan("copyc1", None, [action]))
        assert results[0].status == "FAILED"
        assert results[0].error == "pre-margin-unavailable:position-missing"
        assert stack.fake.margin_adjust_log == []
    finally:
        await stack.db.close()


async def test_mid_profit_hedge_join_exact_qty_and_instant_liquidation_parity(tmp_path):
    """Joining a profitable Hedge Mode Boost lock mid-stream matches leader 1:1 qty
    (never turning extra isolated margin into excess exposure), immediately tops up
    isolatedWallet by leader_margin + entry_offset so liquidation matches leader,
    stays 0-command steady on subsequent price moves, and allows scale-in / partial close."""
    stack = await _build_boost_stack(tmp_path, balance="2561.73")
    try:
        # Match Rast Day 5 live state: 0.2 BTC Long @ 59,770.2 (margin 273.18, +$375 uPnL)
        # + 0.2 BTC Short @ 61,694.9 (margin 254.33), live Aster fill = 61,646.0
        await stack.settings.upsert_policy(
            RiskPolicy(
                risk_percent=D("0.01"),
                max_leverage=50,
                max_entry_deviation_pct=D("0.05"),
                enabled=True,
            ),
            "copyc1",
        )
        await stack.fake.set_position_mode("copyc1", True)
        stack.fake.symbol_prices["BTCUSDT"] = D("61646.0")

        long_leg = _master_pos(
            "BTCUSDT",
            "0.2",
            entry="59770.2",
            mark="61646.0",
            leverage=50,
            pos_side=PosSide.LONG,
            isolated_margin="273.18",
            deposit_share="0.10663887",
            stop="59400.0",
            tp="66666.0",
        )
        short_leg = _master_pos(
            "BTCUSDT",
            "-0.2",
            entry="61694.9",
            mark="61646.0",
            leverage=50,
            pos_side=PosSide.SHORT,
            isolated_margin="254.33",
            deposit_share="0.09928056",
            stop="62270.0",
            tp="59700.0",
        )
        await stack.trades.open_trade("BTCUSDT", "LONG", None, direction=1)
        await stack.trades.open_trade("BTCUSDT", "SHORT", None, direction=-1)

        m1 = MasterState(
            available_usdt=D("1649.26"),
            equity_usdt=D("2561.73"),
            positions={long_leg.key: long_leg, short_leg.key: short_leg},
        )
        await stack.reconciler.reconcile(m1, reason="mid-profit-join")

        # 1. Exact 1:1 qty on BOTH legs (NOT oversized 0.221 / 0.206!)
        assert stack.fake.positions[("copyc1", "BTCUSDT:LONG")] == D("0.200")
        assert stack.fake.positions[("copyc1", "BTCUSDT:SHORT")] == D("-0.200")

        # 2. Immediate post-open ADJUST_MARGIN applied liquidation-parity collateral
        # Long desired = 273.18 + 0.2 * (61646.0 - 59770.2) = 648.34 (base IM = 246.584 -> +401.75)
        # Short desired = 254.33 + 0.2 * (61694.9 - 61646.0) = 264.11 (base IM = 246.584 -> +17.52)
        rows = {p.position_side: p for p in await stack.fake.position_risk("copyc1", "BTCUSDT")}
        assert abs(rows["LONG"].isolated_wallet - D("648.34")) <= D("0.02")
        assert abs(rows["SHORT"].isolated_wallet - D("264.11")) <= D("0.02")
        assert len(stack.fake.margin_adjust_log) == 2

        # 3. Price moves to 63,500 (+uPnL) and 60,000 (-uPnL): MUST emit 0 commands!
        for new_px in ("63500.0", "60000.0"):
            stack.fake.symbol_prices["BTCUSDT"] = D(new_px)
            m_tick = MasterState(
                available_usdt=D("1649.26"),
                equity_usdt=D("2561.73"),
                positions={
                    long_leg.key: _master_pos(
                        "BTCUSDT",
                        "0.2",
                        entry="59770.2",
                        mark=new_px,
                        leverage=50,
                        pos_side=PosSide.LONG,
                        isolated_margin="273.18",
                        deposit_share="0.10663887",
                        stop="59400.0",
                        tp="66666.0",
                    ),
                    short_leg.key: _master_pos(
                        "BTCUSDT",
                        "-0.2",
                        entry="61694.9",
                        mark=new_px,
                        leverage=50,
                        pos_side=PosSide.SHORT,
                        isolated_margin="254.33",
                        deposit_share="0.09928056",
                        stop="62270.0",
                        tp="59700.0",
                    ),
                },
            )
            rep_tick = await stack.reconciler.reconcile(m_tick, reason=f"tick-{new_px}")
            assert rep_tick.per_account["copyc1"] == 0

        # 4. Scale-in on mid-profit Long (0.2 -> 0.4 BTC) MUST NOT be blocked by elevated wallet!
        stack.fake.symbol_prices["BTCUSDT"] = D("61646.0")
        long_scaled = _master_pos(
            "BTCUSDT",
            "0.4",
            entry="60708.1",
            mark="61646.0",
            leverage=50,
            pos_side=PosSide.LONG,
            isolated_margin="546.36",
            deposit_share="0.21327775",
            stop="59400.0",
            tp="66666.0",
        )
        m_scale = MasterState(
            available_usdt=D("1376.08"),
            equity_usdt=D("2561.73"),
            positions={long_scaled.key: long_scaled, short_leg.key: short_leg},
        )
        await stack.reconciler.reconcile(m_scale, reason="scale-in-mid-profit")
        assert stack.fake.positions[("copyc1", "BTCUSDT:LONG")] == D("0.400")
    finally:
        await stack.db.close()


async def test_deposit_share_liquidation_beyond_leader_stop_holds_leg_1to1(tmp_path):
    """The leader holds a leg whose stop sits beyond the follower's liquidation price.

    Live case (2026-11-30 22:41Z, Testnet): after a leader scale-in the follower closed its whole
    0.318 BTC leg with ``LIQUIDATION_VIOLATION`` while the leader kept the position. In Deposit
    Share mode the follower mirrors the leader 1:1, so the leg must be kept, not flattened, and
    no unsafe-entry latch may block the next sync.
    """
    stack = await _build_boost_stack(tmp_path, balance="5000")
    try:
        await stack.settings.upsert_policy(
            RiskPolicy(
                risk_percent=D("0.01"),
                max_leverage=50,
                max_entry_deviation_pct=D("0.05"),
                enabled=True,
            ),
            "copyc1",
        )
        await stack.fake.set_position_mode("copyc1", True)
        stack.fake.symbol_prices["BTCUSDT"] = D("100000")
        leg = _master_pos(
            "BTCUSDT",
            "0.2",
            entry="100000",
            mark="100000",
            leverage=50,
            pos_side=PosSide.LONG,
            isolated_margin="400",
            deposit_share="0.08",
            stop="97000",
        )
        await stack.trades.open_trade("BTCUSDT", "LONG", None, direction=1)
        master = MasterState(
            available_usdt=D("4600"),
            equity_usdt=D("5000"),
            positions={leg.key: leg},
        )

        await stack.reconciler.reconcile(master, reason="open-stop-beyond-liquidation")

        rows = {p.position_side: p for p in await stack.fake.position_risk("copyc1", "BTCUSDT")}
        assert rows["LONG"].liquidation_price >= D("97000")  # the violating geometry is real
        assert stack.fake.positions[("copyc1", "BTCUSDT:LONG")] == D("0.200")
        assert not stack.coordinator._unsafe_entry_latches

        await stack.reconciler.reconcile(master, reason="steady-after-open")
        assert stack.fake.positions[("copyc1", "BTCUSDT:LONG")] == D("0.200")
    finally:
        await stack.db.close()


async def test_snapshot_scope_isolates_unlisted_symbol_without_aster_1121_lag(tmp_path):
    """Master holding an unlisted symbol (e.g. SP500USDT on BitBase) must not abort BTCUSDT sync.

    Live incident (2026-11-30 20:19Z & 20:24Z): scoped openOrders queried SP500USDT on AsterDex,
    which returned aster_-1121 and aborted the entire follower recompute for 19-33s until SP500
    scrolled off or closed.
    """
    from copytradeaster.aster.trading_api import AsterError
    from copytradeaster.master.projector import MasterDelta

    stack = await _build_boost_stack(tmp_path, balance="5000")
    try:
        await stack.settings.upsert_policy(
            RiskPolicy(
                risk_percent=D("0.01"),
                max_leverage=50,
                max_entry_deviation_pct=D("0.05"),
                enabled=True,
            ),
            "copyc1",
        )
        await stack.fake.set_position_mode("copyc1", True)
        stack.fake.symbol_prices["BTCUSDT"] = D("60000")

        orig_open_orders = stack.fake.open_orders
        queried_symbols: list[str | None] = []

        async def strict_open_orders(account_id: str, symbol: str | None = None):
            queried_symbols.append(symbol)
            if symbol == "SP500USDT":
                raise AsterError(-1121, "Invalid symbol.")
            return await orig_open_orders(account_id, symbol=symbol)

        stack.fake.open_orders = strict_open_orders  # type: ignore[method-assign]

        btc_leg = _master_pos(
            "BTCUSDT",
            "0.1",
            entry="60000",
            mark="60000",
            leverage=50,
            pos_side=PosSide.LONG,
            isolated_margin="120",
            deposit_share="0.08",
        )
        sp500_leg = _master_pos(
            "SP500USDT",
            "0.42",
            entry="7324.3",
            mark="7330.0",
            leverage=30,
            pos_side=PosSide.SHORT,
            isolated_margin="104.5",
            deposit_share="0.07",
        )
        await stack.trades.open_trade("BTCUSDT", "LONG", None, direction=1)
        await stack.trades.open_trade("SP500USDT", "SHORT", None, direction=-1)
        master = MasterState(
            available_usdt=D("1200"),
            equity_usdt=D("1500"),
            positions={btc_leg.key: btc_leg, sp500_leg.key: sp500_leg},
        )
        scope = build_snapshot_scope(
            whitelist=["BTCUSDT"],
            master_symbols=["BTCUSDT", "SP500USDT"],
            episode_symbols=["SP500USDT"],
        )

        # 1. Scoped reconciler sweep with SP500USDT in scope must NOT query SP500USDT or fail.
        report = await stack.reconciler.reconcile(master, reason="sweep", snapshot_scope=scope)
        assert report.per_account["copyc1"] >= 0
        assert not report.failures
        assert "SP500USDT" not in queried_symbols
        assert stack.fake.positions[("copyc1", "BTCUSDT:LONG")] > D(0)

        # 2. Direct delta with SP500USDT in changed_symbols also succeeds even if filters didn't
        #    strip it (snapshot_reader catches -1121 for non-open-position symbols).
        await stack.coordinator.on_master_delta(
            MasterDelta(frozenset({"BTCUSDT", "SP500USDT"}), master)
        )
        assert stack.coordinator._error_streaks.get("copyc1", 0) == 0
    finally:
        await stack.db.close()


async def test_sp500_to_spy_alias_e2e_open_clamp_20x_steady_and_close(tmp_path):
    """Full E2E: SignalBridgeSource aliases SP500USDT -> SPYUSDT with live latched ratio,
    Coordinator clamps 50x -> 20x preserving deposit_share, places exact $0.01 SL/TP,
    emits 0 commands on steady ticks, and closes flat when leader closes SP500USDT."""
    from copytradeaster.bridge.protocol import BridgeMasterStatePayload
    from copytradeaster.bridge.source import SignalBridgeSource, parse_bridge_symbol_aliases

    stack = await _build_boost_stack(tmp_path, balance="1900.0")
    try:
        await stack.fake.set_position_mode("copyc1", True)
        spy_filters = _sym_filters("SPYUSDT", step="0.01", tick="0.01")
        filters_map = stack.coordinator._filters_provider()
        filters_map["SPYUSDT"] = spy_filters
        stack.fake.extra_symbols["SPYUSDT"] = spy_filters
        stack.fake.symbol_prices["SPYUSDT"] = D("733.60")
        stack.fake.max_leverages["SPYUSDT"] = 20
        await stack.leverage.refresh_catalog()

        async def _live_mark(sym: str) -> D | None:
            return D("733.60") if sym == "SPYUSDT" else None

        source = SignalBridgeSource(
            trades=stack.trades,
            on_delta=stack.coordinator.on_master_delta,
            symbol_aliases=parse_bridge_symbol_aliases("SP500USDT:SPYUSDT:10"),
            known_symbols_provider=lambda: filters_map.keys(),
            live_mark_provider=_live_mark,
        )
        # Leader: SP500USDT SHORT 50X @ 7346.4, mark 7340.0 (live ratio 7340/733.6 = 10.0055),
        # margin 114.0 on 1900 equity (deposit_share = 0.06), SL 7495.0, TP 6700.0
        await source.apply_master_state(
            BridgeMasterStatePayload.model_validate(
                {
                    "schema_version": 1,
                    "source": "pentagonstream",
                    "epoch": "ps-spy-e2e",
                    "seq": 1,
                    "captured_at_ms": 1796100000000,
                    "sent_at_ms": 1796100000100,
                    "stream_is_live": True,
                    "is_scrolled": False,
                    "position_count": 1,
                    "assets_value_usdt": "1900.0",
                    "positions": [
                        {
                            "symbol": "SP500USDT",
                            "pos_side": "SHORT",
                            "margin_type": "ISOLATED",
                            "leverage": 50,
                            "qty": "0.777",
                            "entry_price": "7346.4",
                            "mark_price": "7340.0",
                            "margin_usdt": "114.0",
                            "deposit_share": "0.06000000",
                            "tp_price": "6700.0",
                            "sl_price": "7495.0",
                            "est_liq_price": "7490.0",
                        }
                    ],
                    "events": [],
                }
            )
        )
        rep_open = await stack.reconciler.reconcile(source.state, reason="spy-open")
        assert not rep_open.failures
        assert stack.fake.symbol_leverages[("copyc1", "SPYUSDT")] == 20
        spy_qty = stack.fake.positions[("copyc1", "SPYUSDT:SHORT")]
        assert spy_qty < D(0)
        # Expected qty at 20x for 114 USDT margin on 733.60 SPY: ~3.10 SPY
        assert D("-3.20") <= spy_qty <= D("-2.90")
        open_orders = await stack.fake.open_orders("copyc1", "SPYUSDT")
        by_type = {o.type: o.stop_price for o in open_orders}
        # 7495 / 10.0055 = 749.09, 6700 / 10.0055 = 669.63
        assert by_type["STOP_MARKET"] == D("749.09")
        assert by_type["TAKE_PROFIT_MARKET"] == D("669.63")

        # Next tick: steady price wiggle emits 0 commands (zero SL churn!)
        rep_steady = await stack.reconciler.reconcile(source.state, reason="spy-steady")
        assert rep_steady.per_account["copyc1"] == 0

        # Leader closes SP500USDT -> follower closes SPYUSDT flat cleanly
        await source.apply_master_state(
            BridgeMasterStatePayload.model_validate(
                {
                    "schema_version": 1,
                    "source": "pentagonstream",
                    "epoch": "ps-spy-e2e",
                    "seq": 2,
                    "captured_at_ms": 1796100060000,
                    "sent_at_ms": 1796100060100,
                    "stream_is_live": True,
                    "is_scrolled": False,
                    "position_count": 0,
                    "assets_value_usdt": "1950.0",
                    "positions": [],
                    "events": [
                        {
                            "event_type": "closed",
                            "symbol": "SP500USDT",
                            "pos_side": "SHORT",
                            "occurred_at_ms": 1796100060000,
                        }
                    ],
                }
            )
        )
        rep_close = await stack.reconciler.reconcile(source.state, reason="spy-close")
        assert not rep_close.failures
        assert stack.fake.positions.get(("copyc1", "SPYUSDT:SHORT"), D(0)) == D(0)
    finally:
        await stack.db.close()


async def test_deposit_share_liquidation_beyond_stop_holds_1to1_when_allow_naked_false(tmp_path):
    """Regression (#14): Deposit Share 1:1 with allow_naked_positions=False must NOT churn
    MARKET_OPEN <-> MARKET_CLOSE when follower liquidation sits closer than leader SL."""
    stack = await _build_boost_stack(tmp_path, balance="100", allow_naked_positions=False)
    try:
        await stack.settings.upsert_policy(
            RiskPolicy(
                risk_percent=D("0.01"),
                max_leverage=50,
                max_entry_deviation_pct=D("0.05"),
                enabled=True,
            ),
            "copyc1",
        )
        await stack.fake.set_position_mode("copyc1", True)
        bz_filters = _sym_filters("BZUSDT", step="0.1", tick="0.01")
        stack.fake.extra_symbols["BZUSDT"] = bz_filters
        stack.coordinator._filters_provider()["BZUSDT"] = bz_filters
        stack.fake.symbol_prices["BZUSDT"] = D("80.00")
        stack.fake.max_leverages["BZUSDT"] = 50
        stack.fake.margin_types[("copyc1", "BZUSDT")] = "ISOLATED"
        stack.fake.symbol_leverages[("copyc1", "BZUSDT")] = 50
        await stack.leverage.refresh_catalog()

        orig_pr = stack.fake.position_risk

        async def _bz_pr(account_id: str, symbol: str | None = None):
            rows = await orig_pr(account_id, symbol=symbol)
            for row in rows:
                if row.symbol == "BZUSDT" and row.position_amt > 0:
                    row.liquidation_price = D("79.59")
            return rows

        stack.fake.position_risk = _bz_pr  # type: ignore[method-assign]
        await stack.trades.open_trade("BZUSDT", "LONG", None, direction=1)
        leg = _master_pos(
            "BZUSDT",
            "20",
            entry="80.00",
            mark="80.00",
            leverage=50,
            pos_side=PosSide.LONG,
            isolated_margin="32",
            deposit_share="0.016",
            stop="79.00",
        )
        master = MasterState(
            available_usdt=D("1800"),
            equity_usdt=D("2000"),
            positions={leg.key: leg},
        )

        rep1 = await stack.reconciler.reconcile(master, reason="s1")
        assert not rep1.failures
        opened_qty = stack.fake.positions[("copyc1", "BZUSDT:LONG")]
        assert opened_qty > D(0)

        for i in range(2, 7):
            rep = await stack.reconciler.reconcile(master, reason=f"s{i}")
            assert not rep.failures
            assert rep.per_account["copyc1"] == 0
            assert stack.fake.positions[("copyc1", "BZUSDT:LONG")] == opened_qty
    finally:
        await stack.db.close()


def test_effective_margin_sync_min_delta_scales_for_small_positions() -> None:
    from copytradeaster.trading.planner import effective_margin_sync_min_delta

    assert effective_margin_sync_min_delta(D("1.0"), D("200")) == D("1.0")
    assert effective_margin_sync_min_delta(D("1.0"), D("50")) == D("1.0")
    assert effective_margin_sync_min_delta(D("1.0"), D("20")) == D("0.40")
    assert effective_margin_sync_min_delta(D("1.0"), D("4.81")) == D("0.10")
    assert effective_margin_sync_min_delta(D("0.05"), D("4.81")) == D("0.05")
    assert effective_margin_sync_min_delta(D("0"), D("4.81")) == D("0")


async def test_mid_trade_leverage_drop_and_small_account_margin_topup_20261203(tmp_path):
    """Regression (2026-12-03 12:59-13:46 MSK):
    1. Leader lowers nominal leverage 90x -> 60x keeping isolated margin $96.18 unchanged:
       follower at 90x MUST keep exact per-contract collateral parity ($4.81) with 0 withdrawal.
    2. Leader later adds +$10 ($96.18 -> $106.18) on a small $26.93 follower (scaled +$0.50):
       proportional small-position deadband mirrors +$0.50 immediately even with the default
       $1.00 config, while suppressing sub-$0.10 rounding jitter.
    """
    stack = await _build_boost_stack(tmp_path, balance="26.93", allow_naked_positions=True)
    try:
        await stack.settings.upsert_policy(
            RiskPolicy(
                risk_percent=D("0.01"),
                max_leverage=125,
                max_entry_deviation_pct=D("0.05"),
                enabled=True,
            ),
            "copyc1",
        )
        await stack.fake.set_position_mode("copyc1", True)
        stack.fake.symbol_prices["BTCUSDT"] = D("52896.0")
        stack.fake.max_leverages["BTCUSDT"] = 125
        stack.fake.margin_types[("copyc1", "BTCUSDT")] = "ISOLATED"
        stack.fake.symbol_leverages[("copyc1", "BTCUSDT")] = 90
        await stack.leverage.refresh_catalog()

        # 12:59 MSK: Leader opens 0.1 BTC @ 90x with $96.18 isolated margin (equity $502.25)
        await stack.trades.open_trade("BTCUSDT", "LONG", None, direction=1)
        leg_open = _master_pos(
            "BTCUSDT",
            "0.1",
            entry="52896.0",
            mark="52896.0",
            leverage=90,
            pos_side=PosSide.LONG,
            isolated_margin="96.18",
            deposit_share="0.1915",
            stop=None,
        )
        m_open = MasterState(
            available_usdt=D("406.07"),
            equity_usdt=D("502.25"),
            positions={leg_open.key: leg_open},
        )
        rep_open = await stack.reconciler.reconcile(m_open, reason="open-90x")
        assert not rep_open.failures
        assert stack.fake.positions[("copyc1", "BTCUSDT:LONG")] == D("0.005")
        assert stack.fake.symbol_leverages[("copyc1", "BTCUSDT")] == 90
        # Post-open parity top-up brings isolated collateral to ~$4.80 (0.005 / 0.1 * 96.18 = 4.809)
        rows = await stack.fake.position_risk("copyc1", "BTCUSDT")
        long_row = next(r for r in rows if r.position_side == PosSide.LONG)
        assert long_row.isolated_wallet is not None
        assert D("4.80") <= long_row.isolated_wallet <= D("4.82")

        # 13:00 MSK: Leader lowers leverage 90x -> 60x keeping $96.18 margin unchanged
        stack.fake.margin_adjust_log.clear()
        leg_60x = _master_pos(
            "BTCUSDT",
            "0.1",
            entry="52896.0",
            mark="52896.0",
            leverage=60,
            pos_side=PosSide.LONG,
            isolated_margin="96.18",
            deposit_share="0.1915",
            stop=None,
        )
        m_60x = MasterState(
            available_usdt=D("406.07"),
            equity_usdt=D("502.25"),
            positions={leg_60x.key: leg_60x},
        )
        rep_60x = await stack.reconciler.reconcile(m_60x, reason="lower-lev-60x")
        assert not rep_60x.failures
        assert rep_60x.per_account["copyc1"] == 0
        assert stack.fake.margin_adjust_log == []

        # 13:46 MSK: Leader adds +$10 ($96.18 -> $106.18) and sets SL 52,150
        leg_topup = _master_pos(
            "BTCUSDT",
            "0.1",
            entry="52896.0",
            mark="52700.0",
            leverage=60,
            pos_side=PosSide.LONG,
            isolated_margin="106.18",
            deposit_share="0.2200",
            stop="52150.0",
        )
        m_topup = MasterState(
            available_usdt=D("376.47"),
            equity_usdt=D("482.65"),
            positions={leg_topup.key: leg_topup},
        )
        rep_topup = await stack.reconciler.reconcile(m_topup, reason="leader-topup-10")
        assert not rep_topup.failures
        assert len(stack.fake.margin_adjust_log) == 1
        acct, sym, amt, is_add, side_arg = stack.fake.margin_adjust_log[0]
        assert (acct, sym, is_add, side_arg) == ("copyc1", "BTCUSDT", True, "LONG")
        assert D("0.49") <= amt <= D("0.51")

        # Steady-state & sub-$0.10 rounding jitter ($106.18 -> $107.18 = +$0.05) emit 0 commands
        stack.fake.margin_adjust_log.clear()
        assert (await stack.reconciler.reconcile(m_topup, reason="steady-after-topup")).per_account[
            "copyc1"
        ] == 0
        leg_jitter = _master_pos(
            "BTCUSDT",
            "0.1",
            entry="52896.0",
            mark="52700.0",
            leverage=60,
            pos_side=PosSide.LONG,
            isolated_margin="107.18",
            deposit_share="0.2220",
            stop="52150.0",
        )
        m_jitter = MasterState(
            available_usdt=D("375.47"),
            equity_usdt=D("482.65"),
            positions={leg_jitter.key: leg_jitter},
        )
        assert (await stack.reconciler.reconcile(m_jitter, reason="tiny-jitter")).per_account[
            "copyc1"
        ] == 0
        assert stack.fake.margin_adjust_log == []
    finally:
        await stack.db.close()


async def test_ex1_margin_reduce_cushion_prevents_4051_near_floor(tmp_path):
    """EX-1 regression: isolated margin reduction keeps a safety cushion above
    initial_margin + unpnl_loss so inter-request mark drift/fees cannot trigger -4051."""
    from copytradeaster.trading.target_builder import isolated_margin_reduce_cushion

    # Pure cushion scaling across micro, small, real Testnet, and larger positions
    assert isolated_margin_reduce_cushion(D("5"), D("50"), D("0.001")) == D("0.30")
    assert isolated_margin_reduce_cushion(D("20"), D("400"), D("0.001")) == D("1.40")
    assert isolated_margin_reduce_cushion(D("94.19"), D("5651.40"), D("0.001")) == D("7.5352")
    assert isolated_margin_reduce_cushion(D("250"), D("12500"), D("0.001")) == D("17.50")

    # End-to-end repro of Testnet kick_day14_12h BTCUSDT:SHORT near-floor reduction
    stack = await _build_boost_stack(tmp_path, balance="1000")
    stack.fake.symbol_prices["BTCUSDT"] = D("51845")
    try:
        leg_open = _master_pos(
            "BTCUSDT",
            "-0.109",
            entry="51845",
            mark="51845",
            leverage=60,
            pos_side=PosSide.SHORT,
            isolated_margin="94.19",
            deposit_share="0.0942",
        )
        await stack.trades.open_trade("BTCUSDT", "SHORT", None, direction=-1)
        m_open = MasterState(
            available_usdt=D("905.81"), equity_usdt=D("1000"), positions={leg_open.key: leg_open}
        )
        await stack.reconciler.reconcile(m_open, reason="ex1-open")

        # Top up isolated margin by +9.81 USDT (to ~104 USDT wallet)
        leg_topup = _master_pos(
            "BTCUSDT",
            "-0.109",
            entry="51845",
            mark="51845",
            leverage=60,
            pos_side=PosSide.SHORT,
            isolated_margin="104.00",
            deposit_share="0.1040",
        )
        m_topup = MasterState(
            available_usdt=D("896.00"), equity_usdt=D("1000"), positions={leg_topup.key: leg_topup}
        )
        await stack.reconciler.reconcile(m_topup, reason="ex1-topup")
        stack.fake.margin_adjust_log.clear()

        # Price moves against SHORT (uPnL loss = 2.82 USDT) while leader lowers share
        # toward initial margin: buffered floor (~104.54) > wallet (~104.00) -> 0 unsafe type=2!
        stack.fake.symbol_prices["BTCUSDT"] = D("51871")
        stack.fake.unrealized_profits[("copyc1", "BTCUSDT:SHORT")] = D("-2.82")
        leg_drop = _master_pos(
            "BTCUSDT",
            "-0.109",
            entry="51845",
            mark="51871",
            leverage=60,
            pos_side=PosSide.SHORT,
            isolated_margin="94.19",
            deposit_share="0.0942",
        )
        m_drop = MasterState(
            available_usdt=D("905.81"), equity_usdt=D("1000"), positions={leg_drop.key: leg_drop}
        )
        rep = await stack.reconciler.reconcile(m_drop, reason="ex1-near-floor-reduce")
        assert rep.per_account["copyc1"] == 0
        assert stack.fake.margin_adjust_log == []
    finally:
        await stack.db.close()
