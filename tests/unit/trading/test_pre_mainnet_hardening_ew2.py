"""Deterministic regression tests for Wave 2 pre-mainnet executor hardening (EW2-1..EW2-6)."""

from __future__ import annotations

import asyncio
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from pathlib import Path
from types import SimpleNamespace

import pytest

from copytradeaster.app import App
from copytradeaster.aster.models import LeverageBracketDTO, LeverageBracketResponse, OrderDTO
from copytradeaster.aster.trading_api import AsterError
from copytradeaster.bridge.protocol import BridgeHeartbeatPayload, BridgeMasterStatePayload
from copytradeaster.bridge.source import SignalBridgeSource
from copytradeaster.config import Settings
from copytradeaster.domain.models import (
    AccountState,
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
    TargetState,
    ZeroReason,
)
from copytradeaster.master.projector import MasterDelta, MasterState
from copytradeaster.storage.database import Database
from copytradeaster.storage.repositories import (
    AccountRepo,
    CommandRepo,
    CopyTradeRepo,
    OrderLinkRepo,
    ReentryPromptRepo,
    SettingsRepo,
    SyncBasisRepo,
)
from copytradeaster.trading.coordinator import Coordinator, FollowerRuntime
from copytradeaster.trading.executor import Executor
from copytradeaster.trading.external_close import observe_external_follower_closes
from copytradeaster.trading.leverage import LeverageManager
from copytradeaster.trading.master_boundary import DeltaDispatcher, on_delta, periodic_sweep
from copytradeaster.trading.planner import build_plan
from copytradeaster.trading.target_builder import SkipRecord, TargetBuildContext, build_targets

BTC_FILTER = {
    "BTCUSDT": SymbolFilters(
        symbol="BTCUSDT",
        tick_size=Decimal("0.1"),
        step_size=Decimal("0.001"),
        min_qty=Decimal("0.001"),
        max_qty=Decimal("120"),
        market_max_qty=Decimal("120"),
        min_notional=Decimal("5"),
    ),
    "ETHUSDT": SymbolFilters(
        symbol="ETHUSDT",
        tick_size=Decimal("0.01"),
        step_size=Decimal("0.01"),
        min_qty=Decimal("0.01"),
        max_qty=Decimal("1000"),
        market_max_qty=Decimal("1000"),
        min_notional=Decimal("5"),
    ),
    "SOLUSDT": SymbolFilters(
        symbol="SOLUSDT",
        tick_size=Decimal("0.01"),
        step_size=Decimal("0.1"),
        min_qty=Decimal("0.1"),
        max_qty=Decimal("5000"),
        market_max_qty=Decimal("5000"),
        min_notional=Decimal("5"),
    ),
}


def _coid(kind: ActionKind, sym: str, seq: int) -> str:
    return f"ct-{kind.value.lower()}-{seq}"


async def _skip_rec(key: PositionKey, reason: SkipReason) -> SkipRecord:
    return SkipRecord(key.symbol, reason, key.pos_side)


async def _none_fn(*_args, **_kwargs):
    return None


async def _false_fn(*_args, **_kwargs) -> bool:
    return False


# ---------------------------------------------------------------------------
# EW2-1: _confirm() open_orders transient failure must not abort plan/links
# ---------------------------------------------------------------------------


class _TransientOpenOrdersClient:
    def __init__(self, *, fail_open_orders_on_stop: bool = True) -> None:
        self.fail_open_orders_on_stop = fail_open_orders_on_stop
        self.failed_once = False
        self.placed: list[tuple[str, str]] = []
        self._orders: list[OrderDTO] = []
        self._next_oid = 100

    async def place_order(self, _account_id: str, req) -> OrderDTO:
        self._next_oid += 1
        coid = req.new_client_order_id or f"oid-{self._next_oid}"
        self.placed.append((req.type, coid))
        status = "FILLED" if req.type == "MARKET" else "NEW"
        qty = req.quantity or Decimal("0")
        dto = OrderDTO(
            orderId=self._next_oid,
            clientOrderId=coid,
            symbol=req.symbol,
            side=req.side,
            type=req.type,
            status=status,
            origQty=qty,
            executedQty=qty if status == "FILLED" else Decimal("0"),
            avgPrice=Decimal("50000") if status == "FILLED" else Decimal("0"),
            price=Decimal("0"),
            stopPrice=req.stop_price or Decimal("0"),
            reduceOnly=bool(req.reduce_only),
            closePosition=bool(req.close_position),
            positionSide=req.position_side,
            workingType=req.working_type or "MARK_PRICE",
            timeInForce="GTC",
            updateTime=1_796_300_000_000,
        )
        if status == "NEW":
            self._orders.append(dto)
        return dto

    async def open_orders(self, _account_id: str, symbol: str | None = None) -> list[OrderDTO]:
        if (
            self.fail_open_orders_on_stop
            and not self.failed_once
            and any(t == "STOP_MARKET" for t, _ in self.placed)
        ):
            self.failed_once = True
            raise AsterError(504, -1007, "openOrders timeout")
        if symbol is None:
            return list(self._orders)
        return [o for o in self._orders if o.symbol == symbol]

    async def query_order(
        self,
        _account_id: str,
        symbol: str,
        *,
        order_id: int | None = None,
        orig_client_order_id: str | None = None,
    ) -> OrderDTO | None:
        for order in self._orders:
            if order.symbol != symbol:
                continue
            if orig_client_order_id and order.client_order_id == orig_client_order_id:
                return order
            if order_id is not None and order.order_id == order_id:
                return order
        return None


@pytest.mark.asyncio
async def test_ew2_1_confirm_open_orders_failure_keeps_tp_links_and_recovers(
    tmp_path: Path,
) -> None:
    db = Database(tmp_path / "ew2_1.sqlite3")
    await db.connect()
    try:
        await db.migrate()
        accounts = AccountRepo(db)
        settings = SettingsRepo(db)
        trades = CopyTradeRepo(db)
        links = OrderLinkRepo(db)
        commands = CommandRepo(db)

        await accounts.upsert("f1", "follower", "f1", "0x" + "11" * 20)
        trade_id = await trades.open_trade("BTCUSDT", "LONG", None, direction=1)
        client = _TransientOpenOrdersClient(fail_open_orders_on_stop=True)
        executor = Executor(
            lambda _: client,
            commands,
            links,
            BTC_FILTER,
            settings=settings,
        )

        plan = ExecutionPlan(
            account_id="f1",
            trade_id=trade_id,
            operation_id="op-ew2-1",
            actions=[
                ExecutionAction(
                    ActionKind.PLACE_STOP,
                    "BTCUSDT",
                    {
                        "symbol": "BTCUSDT",
                        "side": "SELL",
                        "type": "STOP_MARKET",
                        "stopPrice": "49000",
                        "closePosition": True,
                        "positionSide": "LONG",
                        "workingType": "MARK_PRICE",
                    },
                    client_order_id="ct-sl-1",
                    replaces_client_order_id=None,
                    priority=20,
                    trade_id=trade_id,
                ),
                ExecutionAction(
                    ActionKind.PLACE_TP,
                    "BTCUSDT",
                    {
                        "symbol": "BTCUSDT",
                        "side": "SELL",
                        "type": "TAKE_PROFIT_MARKET",
                        "stopPrice": "52000",
                        "closePosition": True,
                        "positionSide": "LONG",
                        "workingType": "MARK_PRICE",
                    },
                    client_order_id="ct-tp-1",
                    replaces_client_order_id=None,
                    priority=30,
                    trade_id=trade_id,
                ),
            ],
        )

        results = await executor.submit(plan)
        assert len(results) == 2
        assert results[0].status == "SUBMITTED"
        assert results[0].error is not None
        assert results[0].error.startswith("confirm-open-orders-failed:")
        assert results[1].status == "CONFIRMED"

        placed_types = [t for t, _ in client.placed]
        assert placed_types == ["STOP_MARKET", "TAKE_PROFIT_MARKET"]

        trade_links = await links.by_trade(trade_id)
        link_kinds = sorted(str(r["kind"]) for r in trade_links)
        assert link_kinds == ["PLACE_STOP", "PLACE_TP"]

        # Next in-flight resolution pass confirms the SUBMITTED stop without re-sending.
        resolved = await executor.resolve_in_flight("f1", client=client)  # type: ignore[arg-type]
        assert resolved.confirmed == 1
        assert await commands.in_flight("f1") == []
    finally:
        await db.close()


# ---------------------------------------------------------------------------
# EW2-2: Resync requires expected seq AND supports same-seq count mismatch
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_ew2_2_resync_requires_expected_seq_and_supports_same_seq_count_mismatch(
    tmp_path: Path,
) -> None:
    db = Database(tmp_path / "ew2_2.sqlite3")
    await db.connect()
    try:
        await db.migrate()
        trades = CopyTradeRepo(db)
        now = [100.0]

        async def _noop_delta(_d: MasterDelta) -> None:
            return None

        source = SignalBridgeSource(
            trades=trades,
            on_delta=_noop_delta,
            stale_seconds=60.0,
            clock=lambda: now[0],
        )

        def _pos(sym: str) -> dict:
            return {
                "symbol": sym,
                "pos_side": "LONG",
                "qty": "0.1",
                "entry_price": "50000",
                "mark_price": "50000",
                "leverage": 50,
                "margin_type": "ISOLATED",
                "margin_usdt": "100",
                "deposit_share": "0.10",
            }

        def _ms(epoch: str, seq: int, positions: list[dict]) -> BridgeMasterStatePayload:
            return BridgeMasterStatePayload.model_validate(
                {
                    "schema_version": 1,
                    "source": "pentagonstream",
                    "epoch": epoch,
                    "seq": seq,
                    "sent_at_ms": 1_796_300_000_000 + seq * 1000,
                    "captured_at_ms": 1_796_300_000_000 + seq * 1000,
                    "stream_is_live": True,
                    "is_scrolled": False,
                    "assets_value_usdt": "1000",
                    "positions": positions,
                    "events": [],
                }
            )

        def _hb(epoch: str, seq: int, active: int) -> BridgeHeartbeatPayload:
            return BridgeHeartbeatPayload.model_validate(
                {
                    "schema_version": 1,
                    "source": "pentagonstream",
                    "epoch": epoch,
                    "seq": seq,
                    "sent_at_ms": 1_796_300_000_000 + seq * 1000,
                    "stream_is_live": True,
                    "active_positions": active,
                }
            )

        # Case A: Heartbeat announces seq=15, active=1; intermediate seq=12 must NOT clear resync.
        await source.apply_master_state(_ms("ep-1", 10, []))
        assert source.is_fresh() is True

        hb_a = await source.apply_heartbeat(_hb("ep-1", 15, 1))
        assert hb_a.bridge_stale is True
        assert source.is_fresh() is False

        r_mid = await source.apply_master_state(_ms("ep-1", 12, []))
        assert r_mid.status == "applied"
        assert source.is_fresh() is False

        # Rollback seq=11 still rejected.
        r_old = await source.apply_master_state(_ms("ep-1", 11, []))
        assert r_old.status == "duplicate"
        assert source.last_seq == 12
        assert source.is_fresh() is False

        # Authoritative seq=15, active=1 clears resync.
        r_target = await source.apply_master_state(_ms("ep-1", 15, [_pos("BTCUSDT")]))
        assert r_target.status == "applied"
        assert r_target.recovered_from_stale is True
        assert source.is_fresh() is True
        assert source.active_position_count() == 1

        # Case B: Same-seq count mismatch (seq=15, active=2 vs local active=1).
        hb_b = await source.apply_heartbeat(_hb("ep-1", 15, 2))
        assert hb_b.bridge_stale is True
        assert source.is_fresh() is False

        # Stale same-seq resync with still-wrong count (1 != 2) does not clear resync.
        r_wrong = await source.apply_master_state(_ms("ep-1", 15, [_pos("BTCUSDT")]))
        assert r_wrong.status == "applied"
        assert source.is_fresh() is False

        # Authoritative same-seq resync with active=2 applies AND clears resync!
        r_fix = await source.apply_master_state(_ms("ep-1", 15, [_pos("BTCUSDT"), _pos("ETHUSDT")]))
        assert r_fix.status == "applied"
        assert r_fix.recovered_from_stale is True
        assert source.is_fresh() is True
        assert source.active_position_count() == 2

        # Case C: Epoch mismatch heartbeats keep highest expected seq on the new epoch.
        await source.apply_heartbeat(_hb("ep-2", 7, 1))
        await source.apply_heartbeat(_hb("ep-2", 4, 0))
        r_ep2_low = await source.apply_master_state(_ms("ep-2", 5, []))
        assert r_ep2_low.status == "applied"
        assert source.is_fresh() is False
        r_ep2_hi = await source.apply_master_state(_ms("ep-2", 7, [_pos("BTCUSDT")]))
        assert r_ep2_hi.status == "applied"
        assert source.is_fresh() is True
    finally:
        await db.close()


# ---------------------------------------------------------------------------
# EW2-3: Scrolled close preserved across unscrolled->scrolled & publisher restart
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_ew2_3_scrolled_close_preserved_across_unscrolled_transition_and_restart(
    tmp_path: Path,
) -> None:
    db = Database(tmp_path / "ew2_3.sqlite3")
    await db.connect()
    try:
        await db.migrate()
        trades = CopyTradeRepo(db)
        deltas: list[MasterDelta] = []

        async def _on_delta(d: MasterDelta) -> None:
            deltas.append(d)

        source = SignalBridgeSource(trades=trades, on_delta=_on_delta)

        def _item(sym: str, price: str) -> dict:
            return {
                "symbol": sym,
                "pos_side": "LONG",
                "qty": "1",
                "entry_price": price,
                "mark_price": price,
                "leverage": 20,
                "margin_type": "ISOLATED",
                "margin_usdt": "100",
                "deposit_share": "0.10",
            }

        def _frame(
            epoch: str, seq: int, *, scrolled: bool, positions: list[dict], live: bool = True
        ) -> BridgeMasterStatePayload:
            return BridgeMasterStatePayload.model_validate(
                {
                    "schema_version": 1,
                    "source": "pentagonstream",
                    "epoch": epoch,
                    "seq": seq,
                    "sent_at_ms": 1_796_300_000_000 + seq * 1000,
                    "captured_at_ms": 1_796_300_000_000 + seq * 1000,
                    "stream_is_live": live,
                    "is_scrolled": scrolled,
                    "assets_value_usdt": "1000",
                    "positions": positions,
                    "events": [],
                }
            )

        btc_k = PositionKey("BTCUSDT", PosSide.LONG)
        eth_k = PositionKey("ETHUSDT", PosSide.LONG)
        sol_k = PositionKey("SOLUSDT", PosSide.LONG)

        # Open BTC + ETH + SOL unscrolled.
        await source.apply_master_state(
            _frame(
                "ep-1",
                1,
                scrolled=False,
                positions=[
                    _item("BTCUSDT", "50000"),
                    _item("ETHUSDT", "3000"),
                    _item("SOLUSDT", "100"),
                ],
            )
        )
        # Unscrolled close of ETH (BTC + SOL stay open).
        await source.apply_master_state(
            _frame(
                "ep-1",
                2,
                scrolled=False,
                positions=[_item("BTCUSDT", "50000"), _item("SOLUSDT", "100")],
            )
        )
        # Subsequent scrolled frame showing BTC with updated mark (SOL open off-screen, ETH closed).
        await source.apply_master_state(
            _frame("ep-1", 3, scrolled=True, positions=[_item("BTCUSDT", "50100")])
        )

        # Coalesce seq=2 (unscrolled) + seq=3 (scrolled) via DeltaDispatcher.
        dispatched: list[MasterDelta] = []
        gate = asyncio.Event()

        async def _slow_dispatch(d: MasterDelta) -> None:
            if not dispatched:
                await gate.wait()
            dispatched.append(d)

        disp = DeltaDispatcher(_slow_dispatch)
        disp.enqueue(deltas[0])
        disp.enqueue(deltas[1])
        disp.enqueue(deltas[2])
        gate.set()
        await disp.wait_idle(timeout_s=5.0)
        coalesced_state = dispatched[-1].state

        actual = AccountState(
            account_id="f1",
            available_usdt=Decimal("800"),
            equity_usdt=Decimal("1000"),
            positions={
                btc_k: PositionState(
                    btc_k,
                    Decimal("0.01"),
                    Decimal("50000"),
                    20,
                    Decimal("50000"),
                    Decimal("48000"),
                    margin_type="ISOLATED",
                ),
                eth_k: PositionState(
                    eth_k,
                    Decimal("0.10"),
                    Decimal("3000"),
                    20,
                    Decimal("3000"),
                    Decimal("2800"),
                    margin_type="ISOLATED",
                ),
                sol_k: PositionState(
                    sol_k,
                    Decimal("1.0"),
                    Decimal("100"),
                    20,
                    Decimal("100"),
                    Decimal("90"),
                    margin_type="ISOLATED",
                ),
            },
            symbol_leverages={"BTCUSDT": 20, "ETHUSDT": 20, "SOLUSDT": 20},
            symbol_margin_types={
                "BTCUSDT": "ISOLATED",
                "ETHUSDT": "ISOLATED",
                "SOLUSDT": "ISOLATED",
            },
        )

        for label, mstate in [("coalesced", coalesced_state), ("reconciler", source.state)]:
            ctx = TargetBuildContext(
                account_id="f1",
                master=mstate,
                actual=actual,
                policy=RiskPolicy(Decimal("0.01"), 50, Decimal("0.10"), True, True),
                client=None,
                master_fresh=True,
                entries_allowed=True,
                whitelist={"BTCUSDT", "ETHUSDT", "SOLUSDT"},
                filters_by_symbol=BTC_FILTER,
                fee_buffer=Decimal("0.001"),
                leverage=None,
                operator_max_leverage=None,
                liquidation_buffer_pct=Decimal("0.005"),
                max_total_risk_pct=None,
                basis=None,
                skip_record=_skip_rec,
                external_close_block_reason=_none_fn,
                own_protective_filled=_false_fn,
                ended_by_own_protective=_false_fn,
                prev_master_abs=_none_fn,
                sizing_mode="deposit_share",
                allow_naked_positions=True,
            )
            targets, _ = await build_targets(ctx)
            by_key = {t.key: t for t in targets}
            assert (
                eth_k in by_key
                and by_key[eth_k].qty == 0
                and by_key[eth_k].zero_reason == ZeroReason.MASTER_CLOSED
            ), label
            assert sol_k in by_key and by_key[sol_k].qty == Decimal("1.0"), label

        # Publisher restart (ep-2) straight into scrolled frame still closes ETH and protects SOL!
        await source.apply_master_state(
            _frame("ep-2", 1, scrolled=True, positions=[_item("BTCUSDT", "50000")])
        )
        ctx_ep2 = TargetBuildContext(
            account_id="f1",
            master=source.state,
            actual=actual,
            policy=RiskPolicy(Decimal("0.01"), 50, Decimal("0.10"), True, True),
            client=None,
            master_fresh=True,
            entries_allowed=True,
            whitelist={"BTCUSDT", "ETHUSDT", "SOLUSDT"},
            filters_by_symbol=BTC_FILTER,
            fee_buffer=Decimal("0.001"),
            leverage=None,
            operator_max_leverage=None,
            liquidation_buffer_pct=Decimal("0.005"),
            max_total_risk_pct=None,
            basis=None,
            skip_record=_skip_rec,
            external_close_block_reason=_none_fn,
            own_protective_filled=_false_fn,
            ended_by_own_protective=_false_fn,
            prev_master_abs=_none_fn,
            sizing_mode="deposit_share",
            allow_naked_positions=True,
        )
        targets_ep2, _ = await build_targets(ctx_ep2)
        by_key_ep2 = {t.key: t for t in targets_ep2}
        assert (
            eth_k in by_key_ep2
            and by_key_ep2[eth_k].qty == 0
            and by_key_ep2[eth_k].zero_reason == ZeroReason.MASTER_CLOSED
        )
        assert sol_k in by_key_ep2 and by_key_ep2[sol_k].qty == Decimal("1.0")

        # Cold follower restart + scrolled frame: closed ETH closes; open SOL stays frozen.
        cold_source = SignalBridgeSource(trades=trades, on_delta=_on_delta)
        await cold_source.apply_master_state(
            _frame("ep-3", 1, scrolled=True, positions=[_item("BTCUSDT", "50000")])
        )
        ctx_cold = TargetBuildContext(
            account_id="f1",
            master=cold_source.state,
            actual=actual,
            policy=RiskPolicy(Decimal("0.01"), 50, Decimal("0.10"), True, True),
            client=None,
            master_fresh=True,
            entries_allowed=True,
            whitelist={"BTCUSDT", "ETHUSDT", "SOLUSDT"},
            filters_by_symbol=BTC_FILTER,
            fee_buffer=Decimal("0.001"),
            leverage=None,
            operator_max_leverage=None,
            liquidation_buffer_pct=Decimal("0.005"),
            max_total_risk_pct=None,
            basis=None,
            skip_record=_skip_rec,
            external_close_block_reason=_none_fn,
            own_protective_filled=_false_fn,
            ended_by_own_protective=_false_fn,
            prev_master_abs=_none_fn,
            sizing_mode="deposit_share",
            allow_naked_positions=True,
        )
        targets_cold, _ = await build_targets(ctx_cold)
        by_key_cold = {t.key: t for t in targets_cold}
        assert (
            eth_k in by_key_cold
            and by_key_cold[eth_k].qty == 0
            and by_key_cold[eth_k].zero_reason == ZeroReason.MASTER_CLOSED
        )
        assert sol_k not in by_key_cold
    finally:
        await db.close()


# ---------------------------------------------------------------------------
# EW2-4: stop_risk ISOLATED downshift guard & deposit_share bracket cap
# ---------------------------------------------------------------------------


class _TieredLevStub:
    def __init__(self, *, confirmed_lev: int = 60) -> None:
        self._confirmed = confirmed_lev

    async def ensure_symbol_max_leverage(
        self, symbol: str, *, notional: Decimal | None = None
    ) -> int:
        if notional is not None and notional > Decimal("5000"):
            return 50
        return 100

    def is_ready(self, _a: str, _s: str) -> bool:
        return True

    def confirmed(self, _a: str, _s: str) -> int:
        return self._confirmed

    def request_prepare(self, _a: str, _s: str) -> None:
        pass


@pytest.mark.asyncio
async def test_ew2_4_stop_risk_isolated_no_downshift_and_deposit_share_bracket_cap() -> None:
    long_k = PositionKey("BTCUSDT", PosSide.LONG)
    short_k = PositionKey("BTCUSDT", PosSide.SHORT)

    # Case A1: stop_risk occupied ISOLATED at 60x; tight SHORT stop -> fail closed, no -4161.
    actual_a1 = AccountState(
        account_id="f1",
        available_usdt=Decimal("5000"),
        equity_usdt=Decimal("5000"),
        positions={
            long_k: PositionState(
                long_k,
                Decimal("0.050"),
                Decimal("50000"),
                60,
                Decimal("50000"),
                Decimal("49200"),
                margin_type="ISOLATED",
                isolated_margin=Decimal("500"),
                isolated_wallet=Decimal("500"),
                stop=ProtectiveOrder(
                    "ct-l-sl",
                    1,
                    "STOP_MARKET",
                    Side.SELL,
                    Decimal("49500"),
                    True,
                    True,
                    "MARK_PRICE",
                ),
            )
        },
        symbol_leverages={"BTCUSDT": 60},
        symbol_margin_types={"BTCUSDT": "ISOLATED"},
        symbol_mark_prices={"BTCUSDT": Decimal("50000")},
    )
    master_a1 = MasterState(
        available_usdt=Decimal("5000"),
        equity_usdt=Decimal("5000"),
        stream_is_live=True,
        positions={
            long_k: PositionState(
                long_k,
                Decimal("0.050"),
                Decimal("50000"),
                60,
                Decimal("50000"),
                Decimal("49200"),
                margin_type="ISOLATED",
                isolated_margin=Decimal("500"),
                isolated_wallet=Decimal("500"),
                stop=ProtectiveOrder(
                    "m-l-sl",
                    1,
                    "STOP_MARKET",
                    Side.SELL,
                    Decimal("49500"),
                    True,
                    True,
                    "MARK_PRICE",
                ),
            ),
            short_k: PositionState(
                short_k,
                Decimal("-0.050"),
                Decimal("50000"),
                50,
                Decimal("50000"),
                Decimal("51000"),
                margin_type="ISOLATED",
                isolated_margin=Decimal("500"),
                isolated_wallet=Decimal("500"),
                stop=ProtectiveOrder(
                    "m-s-sl", 2, "STOP_MARKET", Side.BUY, Decimal("50200"), True, True, "MARK_PRICE"
                ),
            ),
        },
    )
    ctx_a1 = TargetBuildContext(
        account_id="f1",
        master=master_a1,
        actual=actual_a1,
        policy=RiskPolicy(Decimal("0.02"), 50, Decimal("0.10"), True, True),
        client=None,
        master_fresh=True,
        entries_allowed=True,
        whitelist={"BTCUSDT"},
        filters_by_symbol=BTC_FILTER,
        fee_buffer=Decimal("0.001"),
        leverage=_TieredLevStub(confirmed_lev=60),  # type: ignore[arg-type]
        operator_max_leverage=None,
        liquidation_buffer_pct=Decimal("0.005"),
        max_total_risk_pct=None,
        basis=None,
        skip_record=_skip_rec,
        external_close_block_reason=_none_fn,
        own_protective_filled=_false_fn,
        ended_by_own_protective=_false_fn,
        prev_master_abs=_none_fn,
        sizing_mode="stop_risk",
    )
    targets_a1, skips_a1 = await build_targets(ctx_a1)
    plan_a1 = build_plan(actual_a1, TargetState("f1", targets_a1), BTC_FILTER, _coid)
    assert not any(a.kind == ActionKind.SET_LEVERAGE for a in plan_a1.actions)
    assert not any(a.kind == ActionKind.MARKET_OPEN for a in plan_a1.actions)
    assert any(
        s.pos_side == PosSide.SHORT and s.reason == SkipReason.INSUFFICIENT_MARGIN for s in skips_a1
    )

    # Case A2: stop_risk occupied ISOLATED at 20x (safe), confirmed=10 -> keep 20x, no SET_LEVERAGE.
    actual_a2 = AccountState(
        account_id="f1",
        available_usdt=Decimal("5000"),
        equity_usdt=Decimal("5000"),
        positions={
            long_k: PositionState(
                long_k,
                Decimal("0.050"),
                Decimal("50000"),
                20,
                Decimal("50000"),
                Decimal("47600"),
                margin_type="ISOLATED",
                isolated_margin=Decimal("500"),
                isolated_wallet=Decimal("500"),
                stop=ProtectiveOrder(
                    "ct-l-sl",
                    1,
                    "STOP_MARKET",
                    Side.SELL,
                    Decimal("49500"),
                    True,
                    True,
                    "MARK_PRICE",
                ),
            )
        },
        symbol_leverages={"BTCUSDT": 20},
        symbol_margin_types={"BTCUSDT": "ISOLATED"},
        symbol_mark_prices={"BTCUSDT": Decimal("50000")},
    )
    ctx_a2 = TargetBuildContext(
        account_id="f1",
        master=master_a1,
        actual=actual_a2,
        policy=RiskPolicy(Decimal("0.02"), 50, Decimal("0.10"), True, True),
        client=None,
        master_fresh=True,
        entries_allowed=True,
        whitelist={"BTCUSDT"},
        filters_by_symbol=BTC_FILTER,
        fee_buffer=Decimal("0.001"),
        leverage=_TieredLevStub(confirmed_lev=10),  # type: ignore[arg-type]
        operator_max_leverage=None,
        liquidation_buffer_pct=Decimal("0.005"),
        max_total_risk_pct=None,
        basis=None,
        skip_record=_skip_rec,
        external_close_block_reason=_none_fn,
        own_protective_filled=_false_fn,
        ended_by_own_protective=_false_fn,
        prev_master_abs=_none_fn,
        sizing_mode="stop_risk",
    )
    targets_a2, skips_a2 = await build_targets(ctx_a2)
    assert skips_a2 == []
    short_target_a2 = next(t for t in targets_a2 if t.key == short_k)
    assert short_target_a2.leverage == 20
    plan_a2 = build_plan(actual_a2, TargetState("f1", targets_a2), BTC_FILTER, _coid)
    assert not any(a.kind == ActionKind.SET_LEVERAGE for a in plan_a2.actions)
    assert any(a.kind == ActionKind.MARKET_OPEN for a in plan_a2.actions)

    # Case B1: deposit_share occupied ISOLATED 100x scale-in capped to $5,000 bracket (stub).
    async def _prev_08(*_a, **_kw) -> Decimal:
        return Decimal("0.080")

    actual_b = AccountState(
        account_id="f1",
        available_usdt=Decimal("5000"),
        equity_usdt=Decimal("5000"),
        positions={
            long_k: PositionState(
                long_k,
                Decimal("0.080"),
                Decimal("50000"),
                100,
                Decimal("50000"),
                Decimal("49600"),
                margin_type="ISOLATED",
                isolated_margin=Decimal("40"),
                isolated_wallet=Decimal("40"),
            )
        },
        symbol_leverages={"BTCUSDT": 100},
        symbol_margin_types={"BTCUSDT": "ISOLATED"},
        symbol_mark_prices={"BTCUSDT": Decimal("50000")},
    )
    master_b = MasterState(
        available_usdt=Decimal("4800"),
        equity_usdt=Decimal("5000"),
        stream_is_live=True,
        positions={
            long_k: PositionState(
                long_k,
                Decimal("0.240"),
                Decimal("50000"),
                100,
                Decimal("50000"),
                Decimal("49600"),
                margin_type="ISOLATED",
                isolated_margin=Decimal("120"),
                isolated_wallet=Decimal("120"),
                deposit_share=Decimal("0.024"),
            )
        },
    )
    ctx_b1 = TargetBuildContext(
        account_id="f1",
        master=master_b,
        actual=actual_b,
        policy=RiskPolicy(Decimal("0.01"), 100, Decimal("0.10"), True, True),
        client=None,
        master_fresh=True,
        entries_allowed=True,
        whitelist={"BTCUSDT"},
        filters_by_symbol=BTC_FILTER,
        fee_buffer=Decimal("0.001"),
        leverage=_TieredLevStub(),  # type: ignore[arg-type]
        operator_max_leverage=None,
        liquidation_buffer_pct=Decimal("0.005"),
        max_total_risk_pct=None,
        basis=None,
        skip_record=_skip_rec,
        external_close_block_reason=_none_fn,
        own_protective_filled=_false_fn,
        ended_by_own_protective=_false_fn,
        prev_master_abs=_prev_08,
        sizing_mode="deposit_share",
        allow_naked_positions=True,
    )
    targets_b1, skips_b1 = await build_targets(ctx_b1)
    assert skips_b1 == []
    assert targets_b1[0].qty == Decimal("0.100")
    assert targets_b1[0].leverage == 100
    assert abs(targets_b1[0].qty) * Decimal("50000") == Decimal("5000")

    # Case B2: Real LeverageManager brackets + zero headroom at $5,000 -> preserve_master_ref.
    class _BracketClient:
        async def leverage_bracket(self, _aid: str, symbol: str):
            return LeverageBracketResponse(
                symbol=symbol,
                brackets=[
                    LeverageBracketDTO(
                        bracket=1,
                        initialLeverage=100,
                        notionalFloor=Decimal("0"),
                        notionalCap=Decimal("5000"),
                    ),
                    LeverageBracketDTO(
                        bracket=2,
                        initialLeverage=50,
                        notionalFloor=Decimal("5000"),
                        notionalCap=Decimal("50000"),
                    ),
                ],
            )

    lev_mgr = LeverageManager(
        client_for=lambda _a: _BracketClient(),
        symbols=["BTCUSDT"],
        accounts=lambda: ["f1"],
    )
    await lev_mgr.refresh_catalog(["BTCUSDT"])
    assert lev_mgr.max_notional_for_leverage("BTCUSDT", 100) == Decimal("5000")
    assert lev_mgr.max_notional_for_leverage("BTCUSDT", 50) == Decimal("50000")

    actual_full = AccountState(
        account_id="f1",
        available_usdt=Decimal("5000"),
        equity_usdt=Decimal("5000"),
        positions={
            long_k: PositionState(
                long_k,
                Decimal("0.100"),
                Decimal("50000"),
                100,
                Decimal("50000"),
                Decimal("49600"),
                margin_type="ISOLATED",
                isolated_margin=Decimal("50"),
                isolated_wallet=Decimal("50"),
            )
        },
        symbol_leverages={"BTCUSDT": 100},
        symbol_margin_types={"BTCUSDT": "ISOLATED"},
        symbol_mark_prices={"BTCUSDT": Decimal("50000")},
    )
    ctx_b2 = TargetBuildContext(
        account_id="f1",
        master=master_b,
        actual=actual_full,
        policy=RiskPolicy(Decimal("0.01"), 100, Decimal("0.10"), True, True),
        client=None,
        master_fresh=True,
        entries_allowed=True,
        whitelist={"BTCUSDT"},
        filters_by_symbol=BTC_FILTER,
        fee_buffer=Decimal("0.001"),
        leverage=lev_mgr,
        operator_max_leverage=None,
        liquidation_buffer_pct=Decimal("0.005"),
        max_total_risk_pct=None,
        basis=None,
        skip_record=_skip_rec,
        external_close_block_reason=_none_fn,
        own_protective_filled=_false_fn,
        ended_by_own_protective=_false_fn,
        prev_master_abs=_prev_08,
        sizing_mode="deposit_share",
        allow_naked_positions=True,
    )
    targets_b2, skips_b2 = await build_targets(ctx_b2)
    assert targets_b2[0].qty == Decimal("0.100")
    assert targets_b2[0].preserve_master_ref is True
    assert any(s.reason == SkipReason.INSUFFICIENT_MARGIN for s in skips_b2)

    # Case B3: deposit_share occupied ISOLATED fresh opposite-side HEDGE entry caps at bracket.
    master_hedge = MasterState(
        available_usdt=Decimal("4800"),
        equity_usdt=Decimal("5000"),
        stream_is_live=True,
        positions={
            long_k: actual_b.positions[long_k],
            short_k: PositionState(
                short_k,
                Decimal("-0.080"),
                Decimal("50000"),
                100,
                Decimal("50000"),
                Decimal("50400"),
                margin_type="ISOLATED",
                isolated_margin=Decimal("40"),
                isolated_wallet=Decimal("40"),
                deposit_share=Decimal("0.008"),
            ),
        },
    )
    ctx_b3 = TargetBuildContext(
        account_id="f1",
        master=master_hedge,
        actual=actual_b,
        policy=RiskPolicy(Decimal("0.01"), 100, Decimal("0.10"), True, True),
        client=None,
        master_fresh=True,
        entries_allowed=True,
        whitelist={"BTCUSDT"},
        filters_by_symbol=BTC_FILTER,
        fee_buffer=Decimal("0.001"),
        leverage=lev_mgr,
        operator_max_leverage=None,
        liquidation_buffer_pct=Decimal("0.005"),
        max_total_risk_pct=None,
        basis=None,
        skip_record=_skip_rec,
        external_close_block_reason=_none_fn,
        own_protective_filled=_false_fn,
        ended_by_own_protective=_false_fn,
        prev_master_abs=_prev_08,
        sizing_mode="deposit_share",
        allow_naked_positions=True,
    )
    targets_b3, _ = await build_targets(ctx_b3)
    short_b3 = next(t for t in targets_b3 if t.key == short_k)
    assert short_b3.qty == Decimal("-0.020")
    assert short_b3.leverage == 100


# ---------------------------------------------------------------------------
# EW2-5: gen=0 SKIPPED does not poison gen=1; concurrent liq + engine close
# ---------------------------------------------------------------------------


class _ConcurrentLiqOrdersClient:
    def __init__(self, closing_coid: str) -> None:
        self._closing_coid = closing_coid

    async def query_order(self, _aid: str, _sym: str, **_kw):
        return None

    async def all_orders(self, _aid: str, _sym: str, *, limit: int = 50) -> list[OrderDTO]:
        now_ms = int(datetime.now(UTC).timestamp() * 1000)
        return [
            OrderDTO(
                orderId=100,
                clientOrderId="ct-open-1",
                symbol="BTCUSDT",
                side=Side.BUY,
                type="MARKET",
                status="FILLED",
                origQty=Decimal("0.100"),
                executedQty=Decimal("0.100"),
                avgPrice=Decimal("50000"),
                price=Decimal(0),
                stopPrice=Decimal(0),
                reduceOnly=False,
                closePosition=False,
                positionSide=PosSide.LONG,
                workingType="MARK_PRICE",
                timeInForce="GTC",
                updateTime=now_ms - 5000,
            ),
            OrderDTO(
                orderId=101,
                clientOrderId="autoclose-99999",
                symbol="BTCUSDT",
                side=Side.SELL,
                type="LIQUIDATION",
                status="FILLED",
                origQty=Decimal("0.050"),
                executedQty=Decimal("0.050"),
                avgPrice=Decimal("49000"),
                price=Decimal(0),
                stopPrice=Decimal(0),
                reduceOnly=False,
                closePosition=False,
                positionSide=PosSide.LONG,
                workingType="MARK_PRICE",
                timeInForce="GTC",
                updateTime=now_ms - 1005,
            ),
            OrderDTO(
                orderId=102,
                clientOrderId=self._closing_coid,
                symbol="BTCUSDT",
                side=Side.SELL,
                type="MARKET",
                status="FILLED",
                origQty=Decimal("0.050"),
                executedQty=Decimal("0.050"),
                avgPrice=Decimal("49000"),
                price=Decimal(0),
                stopPrice=Decimal(0),
                reduceOnly=False,
                closePosition=False,
                positionSide=PosSide.LONG,
                workingType="MARK_PRICE",
                timeInForce="GTC",
                updateTime=now_ms - 1000,
            ),
        ]


@pytest.mark.asyncio
async def test_ew2_5_skipped_prompt_scoped_to_generation_and_concurrent_liq_engine_close(
    tmp_path: Path,
) -> None:
    db = Database(tmp_path / "ew2_5.sqlite3")
    await db.connect()
    try:
        await db.migrate()
        accounts = AccountRepo(db)
        settings = SettingsRepo(db)
        trades = CopyTradeRepo(db)
        links = OrderLinkRepo(db)
        commands = CommandRepo(db)
        basis = SyncBasisRepo(db)
        prompts = ReentryPromptRepo(db)

        await accounts.upsert("f1", "follower", "f1", "0x" + "11" * 20)
        policy = RiskPolicy(Decimal("0.01"), 100, Decimal("0.10"), True, True)
        await settings.upsert_policy(policy, "f1")

        t1 = await trades.open_trade("BTCUSDT", "LONG", None, direction=1)
        await basis.observe_episode_qty("f1", "BTCUSDT", "LONG", t1, Decimal("0"), None)
        await basis.mark_own_protective_filled(
            "f1", "BTCUSDT", "LONG", t1, cause="SL", evidence="ct-sl-0"
        )
        t0 = datetime.now(UTC)
        p0, _ = await prompts.create_if_absent(
            account_id="f1",
            symbol="BTCUSDT",
            pos_side="LONG",
            trade_id=t1,
            generation=0,
            cause="SL",
            ttl_seconds=600,
            leader_entry="50000",
            leader_sl="49500",
            now=t0,
        )
        await prompts.consume(
            p0.token, user_id=123, new_status="SKIPPED", now=t0 + timedelta(seconds=5)
        )

        notified: list[str] = []

        async def _on_notify(text: str) -> None:
            notified.append(text)

        ex = _ConcurrentLiqOrdersClient("ct-close-partial")
        fr = FollowerRuntime(account_id="f1", client=ex, identity=None)  # type: ignore[arg-type]
        executor = Executor(lambda _: ex, commands, links, BTC_FILTER, settings=settings)  # type: ignore[arg-type]
        coord = Coordinator(
            followers=[fr],
            settings=settings,
            executor=executor,
            trades=trades,
            links=links,
            filters_provider=lambda: BTC_FILTER,
            app_flags=settings,
            symbol_whitelist=["BTCUSDT"],
            fee_buffer_pct=Decimal("0.001"),
            working_type="MARK_PRICE",
            basis=basis,
            on_notify=_on_notify,
            sizing_mode="deposit_share",
            reentry_prompt_enabled=True,
            reentry_prompt_ttl_s=600,
            reentry_prompts=prompts,
            auto_reentry_on_stop_out=True,
            auto_reentry_max_attempts_per_episode=3,
            auto_reentry_cooldown_s=30,
        )
        key = PositionKey("BTCUSDT", PosSide.LONG)
        master = MasterState(
            available_usdt=Decimal("900"),
            equity_usdt=Decimal("1000"),
            stream_is_live=True,
            positions={
                key: PositionState(
                    key,
                    Decimal("0.100"),
                    Decimal("50000"),
                    50,
                    Decimal("50100"),
                    Decimal("49000"),
                    margin_type="ISOLATED",
                    isolated_margin=Decimal("100"),
                    isolated_wallet=Decimal("100"),
                    deposit_share=Decimal("0.10"),
                    stop=ProtectiveOrder(
                        "m-sl",
                        1,
                        "STOP_MARKET",
                        Side.SELL,
                        Decimal("49500"),
                        False,
                        True,
                        "MARK_PRICE",
                    ),
                )
            },
        )
        actual_flat = AccountState(
            account_id="f1",
            available_usdt=Decimal("1000"),
            equity_usdt=Decimal("1000"),
            positions={},
            symbol_mark_prices={"BTCUSDT": Decimal("50100")},
        )
        skips = [SkipRecord("BTCUSDT", SkipReason.OWN_PROTECTIVE_FILLED, PosSide.LONG, trade_id=t1)]

        # On gen=0, operator SKIPPED still suppresses auto-reentry!
        auto_gen0 = await coord._maybe_auto_reentry_on_stop_out(
            "f1", master, actual_flat, policy, skips, now=t0 + timedelta(seconds=120)
        )
        assert auto_gen0 is False

        # Operator manually re-enters -> gen=1, then stopped out again on gen=1.
        await basis.clear_episode_reentry_block("f1", "BTCUSDT", "LONG", t1)
        await basis.mark_own_protective_filled(
            "f1", "BTCUSDT", "LONG", t1, cause="SL", evidence="ct-sl-1"
        )

        # Case A1: Manual prompt emission works on gen=1 when auto-reentry is disabled.
        coord._auto_reentry_on_stop_out = False
        await coord._maybe_emit_reentry_prompts(
            "f1", master, actual_flat, policy, skips, now=t0 + timedelta(seconds=120)
        )
        latest_p = await prompts.latest_for_leg("f1", "BTCUSDT", "LONG", t1)
        assert latest_p is not None and latest_p.generation == 1 and latest_p.status == "PENDING"

        # Case A2: Auto-reentry succeeds on gen=1 (latest prompt is PENDING, not gen>=1 SKIPPED).
        coord._auto_reentry_on_stop_out = True
        auto_gen1 = await coord._maybe_auto_reentry_on_stop_out(
            "f1", master, actual_flat, policy, skips, now=t0 + timedelta(seconds=160)
        )
        assert auto_gen1 is True

        # Case B1: Partial liq (orderId=101) + newer confirmed engine MARKET_CLOSE (102) -> LIQ.
        await trades.close_trade(t1)
        t2 = await trades.open_trade("BTCUSDT", "LONG", None, direction=1)
        await links.add(t2, "f1", "MARKET_OPEN", "ct-open-1")
        await basis.observe_episode_qty("f1", "BTCUSDT", "LONG", t2, Decimal("0.100"), None)
        await commands.insert(
            "cmd-partial-close",
            "f1",
            t2,
            "MARKET_CLOSE",
            '{"positionSide":"LONG","quantity":"0.050","symbol":"BTCUSDT"}',
            1,
            "ct-close-partial",
        )
        await commands.set_status("cmd-partial-close", "CONFIRMED", executed_qty=Decimal("0.050"))
        await observe_external_follower_closes(
            "f1",
            master,
            actual_flat,
            whitelist={"BTCUSDT"},
            basis=basis,
            trades=trades,
            commands=commands,
            links=links,
            client_lookup=lambda _: ex,
        )
        obs2 = await basis.episode_observation("f1", "BTCUSDT", "LONG", t2)
        assert obs2 is not None
        assert bool(obs2["external_close_blocked"]) is False
        assert bool(obs2["own_protective_filled"]) is True
        assert str(obs2["own_protective_cause"]) == "LIQUIDATION"

        # Case B2 (fail-closed control): Partial liq (101) + newer MANUAL close (102) -> MANUAL.
        await trades.close_trade(t2)
        t3 = await trades.open_trade("BTCUSDT", "LONG", None, direction=1)
        await links.add(t3, "f1", "MARKET_OPEN", "ct-open-1")
        await basis.observe_episode_qty("f1", "BTCUSDT", "LONG", t3, Decimal("0.100"), None)
        manual_ex = _ConcurrentLiqOrdersClient("web-manual-999")
        await observe_external_follower_closes(
            "f1",
            master,
            actual_flat,
            whitelist={"BTCUSDT"},
            basis=basis,
            trades=trades,
            commands=commands,
            links=links,
            client_lookup=lambda _: manual_ex,
        )
        obs3 = await basis.episode_observation("f1", "BTCUSDT", "LONG", t3)
        assert obs3 is not None
        assert bool(obs3["external_close_blocked"]) is True
        assert bool(obs3["own_protective_filled"]) is False
    finally:
        await db.close()


# ---------------------------------------------------------------------------
# EW2-6: Dynamic exchangeInfo filters refresh on sweep & unknown-symbol delta
# ---------------------------------------------------------------------------


class _DynamicInfoClient:
    def __init__(self) -> None:
        self.calls = 0
        self.force_calls = 0
        self.include_newcoin = False
        self.fail_next = False

    async def exchange_info(self, force: bool = False):
        self.calls += 1
        if force:
            self.force_calls += 1
        if self.fail_next:
            self.fail_next = False
            raise RuntimeError("transient exchangeInfo outage")
        filters = {"BTCUSDT": BTC_FILTER["BTCUSDT"]}
        if self.include_newcoin:
            filters["NEWCOINUSDT"] = SymbolFilters(
                "NEWCOINUSDT",
                Decimal("0.001"),
                Decimal("1"),
                Decimal("1"),
                Decimal("100000"),
                Decimal("100000"),
                Decimal("5"),
            )
        return SimpleNamespace(tradable_filters=lambda: filters)


@pytest.mark.asyncio
async def test_ew2_6_dynamic_filters_refresh_on_sweep_and_on_delta(tmp_path: Path) -> None:
    cfg = Settings(
        _env_file=None,
        encryption_key="01" * 32,
        db_path=tmp_path / "ew2_6.sqlite3",
        position_mode="HEDGE",
        master_source="signal_bridge",
        sizing_mode="deposit_share",
        bridge_enabled=True,
        bridge_token="tok-1234",
        symbol_whitelist=["BTCUSDT"],
        allow_dynamic_symbols=True,
        reconcile_interval_s=1,
        master_resnapshot_every_sweeps=1,
    )
    app = App(cfg)
    await app.db.connect()
    try:
        await app.db.migrate()
        dyn = _DynamicInfoClient()
        app.master_client = dyn  # type: ignore[assignment]
        app._filters_cache = (await dyn.exchange_info(force=True)).tradable_filters()
        assert "NEWCOINUSDT" not in app._filters()

        assert app.bridge_source is not None
        await app.bridge_source.apply_master_state(
            BridgeMasterStatePayload.model_validate(
                {
                    "schema_version": 1,
                    "source": "pentagonstream",
                    "epoch": "ep-1",
                    "seq": 1,
                    "sent_at_ms": 1_796_300_001_000,
                    "captured_at_ms": 1_796_300_001_000,
                    "stream_is_live": True,
                    "is_scrolled": False,
                    "assets_value_usdt": "1000",
                    "positions": [],
                    "events": [],
                }
            )
        )

        # Transient failure preserves last known cache without clobbering.
        dyn.fail_next = True
        assert await app._refresh_filters_cache() is False
        assert "BTCUSDT" in app._filters()

        # Newly listed symbol is picked up on periodic_sweep resnapshot.
        dyn.include_newcoin = True

        async def _stop_after() -> None:
            await asyncio.sleep(1.3)
            app.stop_event.set()

        await asyncio.gather(
            periodic_sweep(app, default_resnapshot_every=1),
            _stop_after(),
        )
        assert "NEWCOINUSDT" in app._filters()

        # On-demand rate-limited refresh via on_delta for an unlisted symbol!
        app._filters_cache = {"BTCUSDT": BTC_FILTER["BTCUSDT"]}
        calls_before = dyn.force_calls
        new_k = PositionKey("NEWCOINUSDT", PosSide.LONG)
        delta = MasterDelta(
            changed_symbols=frozenset({"NEWCOINUSDT"}),
            state=MasterState(
                available_usdt=Decimal("900"),
                equity_usdt=Decimal("1000"),
                stream_is_live=True,
                positions={
                    new_k: PositionState(
                        new_k,
                        Decimal("100"),
                        Decimal("1.0"),
                        20,
                        Decimal("1.0"),
                        Decimal("0.9"),
                        margin_type="ISOLATED",
                        isolated_margin=Decimal("10"),
                        isolated_wallet=Decimal("10"),
                        deposit_share=Decimal("0.01"),
                    )
                },
            ),
        )
        await on_delta(app, delta)
        assert dyn.force_calls == calls_before + 1
        assert "NEWCOINUSDT" in app._filters()

        # Repeated unknown symbol within cooldown does not hammer exchangeInfo.
        unknown_k = PositionKey("FAKEUSDT", PosSide.LONG)
        delta2 = MasterDelta(
            changed_symbols=frozenset({"FAKEUSDT"}),
            state=MasterState(
                available_usdt=Decimal("900"),
                equity_usdt=Decimal("1000"),
                stream_is_live=True,
                positions={
                    unknown_k: PositionState(
                        unknown_k,
                        Decimal("10"),
                        Decimal("1.0"),
                        10,
                        Decimal("1.0"),
                        Decimal("0.9"),
                        margin_type="ISOLATED",
                    )
                },
            ),
        )
        await on_delta(app, delta2)
        assert dyn.force_calls == calls_before + 1
    finally:
        await app.http.aclose()
        await app.db.close()
