"""Deterministic regression suite for Wave 1 pre-mainnet executor hardening (E1-E11)."""

from __future__ import annotations

import asyncio
import time
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from pathlib import Path
from unittest.mock import patch

import pytest

from copytradeaster.app import App
from copytradeaster.aster.models import BalanceDTO, OrderDTO, PositionDTO
from copytradeaster.aster.trading_api import AsterError, PlaceOrderRequest
from copytradeaster.bridge.protocol import BridgeHeartbeatPayload, BridgeMasterStatePayload
from copytradeaster.bridge.source import (
    _ALIAS_RATIOS_FLAG_KEY,
    SignalBridgeSource,
    parse_bridge_symbol_aliases,
)
from copytradeaster.cli import main as cli_main
from copytradeaster.config import Settings
from copytradeaster.domain.models import (
    AccountState,
    ActionKind,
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
from copytradeaster.trading.master_boundary import DeltaDispatcher
from copytradeaster.trading.planner import build_plan
from copytradeaster.trading.post_execution import persist_refs
from copytradeaster.trading.snapshot_reader import read_follower_snapshot
from copytradeaster.trading.target_builder import (
    SkipRecord,
    TargetBuildContext,
    _build_master_closed_targets,
    build_targets,
)

BTC_FILTER = SymbolFilters(
    symbol="BTCUSDT",
    tick_size=Decimal("0.1"),
    step_size=Decimal("0.001"),
    min_qty=Decimal("0.001"),
    max_qty=Decimal("120"),
    market_max_qty=Decimal("120"),
    min_notional=Decimal("5"),
)
ETH_FILTER = SymbolFilters(
    symbol="ETHUSDT",
    tick_size=Decimal("0.01"),
    step_size=Decimal("0.001"),
    min_qty=Decimal("0.001"),
    max_qty=Decimal("2000"),
    market_max_qty=Decimal("2000"),
    min_notional=Decimal("5"),
)


class _StubLeverage:
    def __init__(self, vmax: int = 100) -> None:
        self._vmax = vmax

    async def ensure_symbol_max_leverage(self, symbol: str, *, notional=None) -> int:
        del symbol, notional
        return self._vmax

    def is_ready(self, account_id: str, symbol: str) -> bool:
        del account_id, symbol
        return True

    def confirmed(self, account_id: str, symbol: str) -> int:
        del account_id, symbol
        return self._vmax

    def request_prepare(self, account_id: str, symbol: str) -> None:
        del account_id, symbol


def _coid(kind: ActionKind, sym: str, seq: int) -> str:
    return f"ct-{sym}-{kind.value[:6]}-{seq}"


def _bridge_pos(
    symbol: str = "BTCUSDT",
    *,
    pos_side: str = "LONG",
    qty: str = "0.100",
    entry: str = "60000",
    mark: str = "60100",
    margin: str = "120",
    share: str = "0.12",
    sl: str | None = "59000",
    tp: str | None = "63000",
) -> dict:
    return {
        "symbol": symbol,
        "pos_side": pos_side,
        "margin_type": "ISOLATED",
        "leverage": 50,
        "qty": qty,
        "entry_price": entry,
        "mark_price": mark,
        "margin_usdt": margin,
        "deposit_share": share,
        "sl_price": sl,
        "tp_price": tp,
    }


def _bridge_frame(
    seq: int,
    positions: list[dict],
    *,
    epoch: str = "ep-1",
    live: bool = True,
    is_scrolled: bool = False,
    events: list[dict] | None = None,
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
            "is_scrolled": is_scrolled,
            "assets_value_usdt": "1000",
            "positions": positions,
            "events": events or [],
        }
    )


def _bridge_hb(
    seq: int,
    *,
    epoch: str = "ep-1",
    live: bool = True,
    active_positions: int = 1,
) -> BridgeHeartbeatPayload:
    return BridgeHeartbeatPayload.model_validate(
        {
            "schema_version": 1,
            "source": "pentagonstream",
            "epoch": epoch,
            "seq": seq,
            "sent_at_ms": 1_796_300_000_000 + seq * 1000,
            "stream_is_live": live,
            "active_positions": active_positions,
        }
    )


async def _make_tb_ctx(
    master: MasterState,
    actual: AccountState,
    *,
    basis: SyncBasisRepo | None = None,
    prev_map: dict[PositionKey, Decimal] | None = None,
    filters: dict[str, SymbolFilters] | None = None,
) -> TargetBuildContext:
    flt = filters or {"BTCUSDT": BTC_FILTER}

    async def skip_rec(key: PositionKey, reason: SkipReason) -> SkipRecord:
        return SkipRecord(key.symbol, reason, key.pos_side)

    async def none_fn(*_a, **_kw):
        return None

    async def false_fn(*_a, **_kw):
        return False

    async def prev_abs(aid: str, key: PositionKey) -> Decimal | None:
        if prev_map is not None:
            return prev_map.get(key)
        if basis is not None:
            row = await basis.get(aid, key.symbol, key.pos_side.value)
            return Decimal(str(row["master_ref_abs"])) if row else None
        return None

    return TargetBuildContext(
        account_id="f1",
        master=master,
        actual=actual,
        policy=RiskPolicy(Decimal("0.01"), 200, Decimal("0.10"), True, True),
        client=None,
        master_fresh=True,
        entries_allowed=True,
        whitelist=set(flt),
        filters_by_symbol=flt,
        fee_buffer=Decimal("0.001"),
        leverage=_StubLeverage(100),
        operator_max_leverage=None,
        liquidation_buffer_pct=Decimal("0.005"),
        max_total_risk_pct=None,
        basis=basis,
        skip_record=skip_rec,
        external_close_block_reason=none_fn,
        own_protective_filled=false_fn,
        ended_by_own_protective=false_fn,
        prev_master_abs=prev_abs,
        sizing_mode="deposit_share",
        allow_naked_positions=True,
        allow_dynamic_symbols=True,
    )


# ---------------------------------------------------------------------------
# E1: Bridge seq monotonicity under _resync_required + single-tick hb grace
# ---------------------------------------------------------------------------


async def test_e1_bridge_no_seq_rollback_on_resync_and_hb_single_tick_grace(tmp_path: Path):
    db = Database(tmp_path / "e1.sqlite3")
    await db.connect()
    try:
        await db.migrate()
        trades = CopyTradeRepo(db)
        settings = SettingsRepo(db)
        deltas: list[MasterDelta] = []
        now = 100.0

        async def on_delta(d: MasterDelta) -> None:
            deltas.append(d)

        src = SignalBridgeSource(
            trades=trades,
            on_delta=on_delta,
            clock=lambda: now,
            settings=settings,
            heartbeat_lag_grace_seconds=2.0,
        )
        await src.apply_master_state(_bridge_frame(10, []))
        await src.apply_master_state(_bridge_frame(11, [_bridge_pos("BTCUSDT")]))
        assert src.last_seq == 11
        assert src.active_position_count() == 1

        # 1. Single-tick heartbeat race (hb.seq == _last_seq + 1) within grace: NO false stale flap!
        hb12 = await src.apply_heartbeat(_bridge_hb(12, active_positions=2))
        assert hb12.bridge_stale is False
        assert src._resync_required is False
        assert src.is_fresh() is True

        # Delayed old frame seq=10 during grace is rejected as duplicate and keeps state intact.
        r_old_grace = await src.apply_master_state(_bridge_frame(10, []))
        assert r_old_grace.status == "duplicate"
        assert src.last_seq == 11
        assert src.active_position_count() == 1

        # 2. If master-state(seq=12) does not arrive past grace window -> fails closed!
        now += 2.5
        assert src.is_fresh() is False
        assert src.is_contact_stale() is True
        hb12_expired = await src.apply_heartbeat(_bridge_hb(12, active_positions=1))
        assert hb12_expired.bridge_stale is True
        assert src._resync_required is True

        # 3. Even while _resync_required=True, delayed seq=10 AND seq=11 NEVER roll state back!
        delta_count = len(deltas)
        for stale_seq in (10, 11):
            r_stale = await src.apply_master_state(_bridge_frame(stale_seq, []))
            assert r_stale.status == "duplicate"
            assert src.last_seq == 11
            assert src.active_position_count() == 1
            assert len(await trades.all_open()) == 1
            assert src._resync_required is True
            assert src.is_fresh() is False
            assert len(deltas) == delta_count

        # 4. Genuine seq=12 applies cleanly and clears _resync_required.
        r12 = await src.apply_master_state(_bridge_frame(12, [_bridge_pos("BTCUSDT", qty="0.150")]))
        assert r12.status == "applied"
        assert src.last_seq == 12
        assert src._resync_required is False
        assert src.is_fresh() is True

        # 5. Once heartbeat announces new epoch ep-2, a late ep-1 seq=13 cannot clear resync.
        hb_ep2 = await src.apply_heartbeat(_bridge_hb(1, epoch="ep-2", active_positions=0))
        assert hb_ep2.bridge_stale is True
        r_late_ep1 = await src.apply_master_state(_bridge_frame(13, [], epoch="ep-1"))
        assert r_late_ep1.status == "duplicate"
        assert src.epoch == "ep-1"
        assert src._resync_required is True
        r_ep2 = await src.apply_master_state(_bridge_frame(1, [], epoch="ep-2"))
        assert r_ep2.status == "applied"
        assert src.epoch == "ep-2"
        assert src._resync_required is False
    finally:
        await db.close()


# ---------------------------------------------------------------------------
# E2: Scrolled explicit close persists across DeltaDispatcher coalesce & sweeps
# ---------------------------------------------------------------------------


async def test_e2_scrolled_explicit_close_persists_across_coalesce_and_reconcile(tmp_path: Path):
    db = Database(tmp_path / "e2.sqlite3")
    await db.connect()
    try:
        await db.migrate()
        trades = CopyTradeRepo(db)
        settings = SettingsRepo(db)

        first_started = asyncio.Event()
        release_first = asyncio.Event()
        dispatched: list[MasterDelta] = []

        async def handler(delta: MasterDelta) -> None:
            dispatched.append(delta)
            if len(dispatched) == 1:
                first_started.set()
                await release_first.wait()

        dispatcher = DeltaDispatcher(handler)
        src = SignalBridgeSource(
            trades=trades,
            on_delta=lambda d: asyncio.sleep(0, result=dispatcher.enqueue(d)),
            settings=settings,
        )

        btc = _bridge_pos("BTCUSDT", entry="50000", mark="50100")
        eth = _bridge_pos("ETHUSDT", entry="3000", mark="3010")
        await src.apply_master_state(_bridge_frame(1, [btc, eth], is_scrolled=False))
        await first_started.wait()

        # seq=2: scrolled explicit close on BTCUSDT:LONG
        await src.apply_master_state(
            _bridge_frame(
                2,
                [_bridge_pos("ETHUSDT", entry="3000", mark="3015")],
                is_scrolled=True,
                events=[
                    {
                        "event_type": "closed",
                        "symbol": "BTCUSDT",
                        "pos_side": "LONG",
                        "occurred_at_ms": 1_796_300_002_000,
                    }
                ],
            )
        )
        # seq=3: subsequent scrolled tick with events=[]
        await src.apply_master_state(
            _bridge_frame(
                3,
                [_bridge_pos("ETHUSDT", entry="3000", mark="3020")],
                is_scrolled=True,
                events=[],
            )
        )

        release_first.set()
        await dispatcher.wait_idle()
        assert len(dispatched) == 2

        btc_key = PositionKey("BTCUSDT", PosSide.LONG)
        eth_key = PositionKey("ETHUSDT", PosSide.LONG)
        assert dispatched[1].state.visible_keys == frozenset({btc_key, eth_key})
        assert src.state.visible_keys == frozenset({btc_key, eth_key})

        actual = AccountState(
            account_id="f1",
            available_usdt=Decimal("800"),
            equity_usdt=Decimal("1000"),
            positions={
                btc_key: PositionState(
                    key=btc_key,
                    qty=Decimal("0.010"),
                    entry_price=Decimal("50000"),
                    leverage=50,
                    mark_price=Decimal("50100"),
                    liquidation_price=Decimal("49000"),
                    margin_type="ISOLATED",
                ),
                eth_key: PositionState(
                    key=eth_key,
                    qty=Decimal("0.100"),
                    entry_price=Decimal("3000"),
                    leverage=50,
                    mark_price=Decimal("3020"),
                    liquidation_price=Decimal("2900"),
                    margin_type="ISOLATED",
                ),
            },
        )
        for state in (dispatched[1].state, src.state.snapshot_copy()):
            ctx = await _make_tb_ctx(
                state,
                actual,
                filters={"BTCUSDT": BTC_FILTER, "ETHUSDT": ETH_FILTER},
            )
            close_targets = _build_master_closed_targets(ctx)
            assert len(close_targets) == 1
            assert close_targets[0].key == btc_key
            assert close_targets[0].zero_reason is ZeroReason.MASTER_CLOSED

        # Reopen BTCUSDT while scrolled clears it from scrolled_closed_keys
        await src.apply_master_state(_bridge_frame(4, [btc, eth], is_scrolled=True))
        assert btc_key in src.state.positions
        assert btc_key not in src._scrolled_closed_keys
    finally:
        await db.close()


# ---------------------------------------------------------------------------
# E3: HEDGE & ISOLATED effective symbol leverage sizing & zero -4161 downshift
# ---------------------------------------------------------------------------


async def test_e3_hedge_and_isolated_leverage_sizing_and_no_downshift():
    long_key = PositionKey("BTCUSDT", PosSide.LONG)
    short_key = PositionKey("BTCUSDT", PosSide.SHORT)

    # Case A: LONG open @ 50x ISOLATED; leader opens SHORT @ 100x ($100 budget, $150 avail).
    # Must size SHORT for live 50x -> qty=0.100 (margin $100), NOT 0.200 ($200 blowout)!
    actual_a = AccountState(
        account_id="f1",
        available_usdt=Decimal("150"),
        equity_usdt=Decimal("1000"),
        positions={
            long_key: PositionState(
                key=long_key,
                qty=Decimal("0.100"),
                entry_price=Decimal("50000"),
                leverage=50,
                mark_price=Decimal("50000"),
                liquidation_price=Decimal("49000"),
                margin_type="ISOLATED",
                isolated_margin=Decimal("100"),
                isolated_wallet=Decimal("100"),
            )
        },
        symbol_leverages={"BTCUSDT": 50},
        symbol_margin_types={"BTCUSDT": "ISOLATED"},
        symbol_mark_prices={"BTCUSDT": Decimal("50000")},
    )
    master_a = MasterState(
        available_usdt=Decimal("800"),
        equity_usdt=Decimal("1000"),
        stream_is_live=True,
        positions={
            long_key: PositionState(
                key=long_key,
                qty=Decimal("0.100"),
                entry_price=Decimal("50000"),
                leverage=50,
                mark_price=Decimal("50000"),
                liquidation_price=Decimal("49000"),
                margin_type="ISOLATED",
                isolated_margin=Decimal("100"),
                isolated_wallet=Decimal("100"),
                deposit_share=Decimal("0.10"),
            ),
            short_key: PositionState(
                key=short_key,
                qty=Decimal("-0.200"),
                entry_price=Decimal("50000"),
                leverage=100,
                mark_price=Decimal("50000"),
                liquidation_price=Decimal("50500"),
                margin_type="ISOLATED",
                isolated_margin=Decimal("100"),
                isolated_wallet=Decimal("100"),
                deposit_share=Decimal("0.10"),
            ),
        },
    )
    targets_a, _ = await build_targets(
        await _make_tb_ctx(master_a, actual_a, prev_map={long_key: Decimal("0.100")})
    )
    plan_a = build_plan(actual_a, TargetState("f1", targets_a), {"BTCUSDT": BTC_FILTER}, _coid)
    assert [a for a in plan_a.actions if a.kind == ActionKind.SET_LEVERAGE] == []
    open_a = [a for a in plan_a.actions if a.kind == ActionKind.MARKET_OPEN]
    assert len(open_a) == 1
    assert Decimal(open_a[0].payload["quantity"]) == Decimal("0.100")
    assert Decimal(open_a[0].payload["quantity"]) * Decimal("50000") / Decimal("50") == Decimal(
        "100"
    )

    # Case B: LONG open @ 60x ISOLATED; leader opens SHORT @ 50x ISOLATED.
    # Must keep live 60x (zero SET_LEVERAGE -4161 downshift) and size 1:1 (0.100, NOT 0.120).
    actual_b = AccountState(
        account_id="f1",
        available_usdt=Decimal("800"),
        equity_usdt=Decimal("1000"),
        positions={
            long_key: PositionState(
                key=long_key,
                qty=Decimal("0.100"),
                entry_price=Decimal("50000"),
                leverage=60,
                mark_price=Decimal("50000"),
                liquidation_price=Decimal("49200"),
                margin_type="ISOLATED",
                isolated_margin=Decimal("83.33"),
                isolated_wallet=Decimal("83.33"),
            )
        },
        symbol_leverages={"BTCUSDT": 60},
        symbol_margin_types={"BTCUSDT": "ISOLATED"},
        symbol_mark_prices={"BTCUSDT": Decimal("50000")},
    )
    master_b = MasterState(
        available_usdt=Decimal("800"),
        equity_usdt=Decimal("1000"),
        stream_is_live=True,
        positions={
            long_key: PositionState(
                key=long_key,
                qty=Decimal("0.100"),
                entry_price=Decimal("50000"),
                leverage=60,
                mark_price=Decimal("50000"),
                liquidation_price=Decimal("49200"),
                margin_type="ISOLATED",
                isolated_margin=Decimal("83.33"),
                isolated_wallet=Decimal("83.33"),
                deposit_share=Decimal("0.08333"),
            ),
            short_key: PositionState(
                key=short_key,
                qty=Decimal("-0.100"),
                entry_price=Decimal("50000"),
                leverage=50,
                mark_price=Decimal("50000"),
                liquidation_price=Decimal("51000"),
                margin_type="ISOLATED",
                isolated_margin=Decimal("100"),
                isolated_wallet=Decimal("100"),
                deposit_share=Decimal("0.10"),
            ),
        },
    )
    targets_b, _ = await build_targets(
        await _make_tb_ctx(master_b, actual_b, prev_map={long_key: Decimal("0.100")})
    )
    plan_b = build_plan(actual_b, TargetState("f1", targets_b), {"BTCUSDT": BTC_FILTER}, _coid)
    assert [a for a in plan_b.actions if a.kind == ActionKind.SET_LEVERAGE] == []
    open_b = [a for a in plan_b.actions if a.kind == ActionKind.MARKET_OPEN]
    assert len(open_b) == 1
    assert Decimal(open_b[0].payload["quantity"]) == Decimal("0.100")
    assert open_b[0].depends_on_action_id is None

    # Case C: LONG open 0.100 @ 90x ISOLATED; leader drops 90x->60x and scales in to 0.200.
    # Must keep live 90x (zero SET_LEVERAGE -4161 downshift) and scale in +0.100 (1:1).
    actual_c = AccountState(
        account_id="f1",
        available_usdt=Decimal("800"),
        equity_usdt=Decimal("1000"),
        positions={
            long_key: PositionState(
                key=long_key,
                qty=Decimal("0.100"),
                entry_price=Decimal("50000"),
                leverage=90,
                mark_price=Decimal("50000"),
                liquidation_price=Decimal("49500"),
                margin_type="ISOLATED",
                isolated_margin=Decimal("83.33"),
                isolated_wallet=Decimal("83.33"),
            )
        },
        symbol_leverages={"BTCUSDT": 90},
        symbol_margin_types={"BTCUSDT": "ISOLATED"},
        symbol_mark_prices={"BTCUSDT": Decimal("50000")},
    )
    master_c = MasterState(
        available_usdt=Decimal("700"),
        equity_usdt=Decimal("1000"),
        stream_is_live=True,
        positions={
            long_key: PositionState(
                key=long_key,
                qty=Decimal("0.200"),
                entry_price=Decimal("50000"),
                leverage=60,
                mark_price=Decimal("50000"),
                liquidation_price=Decimal("49200"),
                margin_type="ISOLATED",
                isolated_margin=Decimal("166.67"),
                isolated_wallet=Decimal("166.67"),
                deposit_share=Decimal("0.16667"),
            )
        },
    )
    targets_c, _ = await build_targets(
        await _make_tb_ctx(master_c, actual_c, prev_map={long_key: Decimal("0.100")})
    )
    plan_c = build_plan(actual_c, TargetState("f1", targets_c), {"BTCUSDT": BTC_FILTER}, _coid)
    assert [a for a in plan_c.actions if a.kind == ActionKind.SET_LEVERAGE] == []
    open_c = [a for a in plan_c.actions if a.kind == ActionKind.MARKET_OPEN]
    assert len(open_c) == 1
    assert Decimal(open_c[0].payload["quantity"]) == Decimal("0.100")
    assert open_c[0].depends_on_action_id is None

    # Case D: Simultaneous flat HEDGE open (LONG 50x + SHORT 100x) sizes BOTH at 50x!
    actual_d = AccountState(
        account_id="f1",
        available_usdt=Decimal("300"),
        equity_usdt=Decimal("1000"),
        positions={},
        symbol_leverages={"BTCUSDT": 100},
        symbol_margin_types={"BTCUSDT": "ISOLATED"},
        symbol_mark_prices={"BTCUSDT": Decimal("50000")},
    )
    targets_d, _ = await build_targets(await _make_tb_ctx(master_a, actual_d))
    by_key_d = {t.key: t for t in targets_d}
    assert by_key_d[long_key].leverage == 50
    assert by_key_d[short_key].leverage == 50
    assert abs(by_key_d[short_key].qty) == Decimal("0.100")


# ---------------------------------------------------------------------------
# E4: Scale-in + trailed SL -2021 keeps existing closePosition=true stop
# ---------------------------------------------------------------------------


class _ScaleIn2021Exchange:
    def __init__(self, *, initial_qty: Decimal, existing_stop: OrderDTO | None) -> None:
        self.pos_qty = initial_qty
        self.mark = Decimal("59105")
        self.orders: dict[str, OrderDTO] = {}
        if existing_stop is not None:
            self.orders[existing_stop.client_order_id] = existing_stop
        self.next_oid = 200

    async def balance(self, _aid: str) -> list[BalanceDTO]:
        return [
            BalanceDTO(
                asset="USDT",
                balance=Decimal("1000"),
                crossWalletBalance=Decimal("1000"),
                availableBalance=Decimal("800"),
                maxWithdrawAmount=Decimal("800"),
                crossUnPnl=Decimal("0"),
            )
        ]

    async def position_risk(self, _aid: str, symbol: str | None = None) -> list[PositionDTO]:
        del symbol
        return [
            PositionDTO(
                symbol="BTCUSDT",
                positionAmt=self.pos_qty,
                entryPrice=Decimal("59000") if self.pos_qty != 0 else Decimal(0),
                markPrice=self.mark,
                liquidationPrice=Decimal("57500") if self.pos_qty != 0 else Decimal(0),
                leverage=50,
                positionSide=PosSide.LONG,
                marginType="isolated",
                isolatedMargin=Decimal("177"),
                isolatedWallet=Decimal("177"),
                unRealizedProfit=Decimal("0"),
            )
        ]

    async def open_orders(self, _aid: str, symbol: str | None = None) -> list[OrderDTO]:
        del symbol
        return [o for o in self.orders.values() if o.status == "NEW"]

    async def place_order(self, _aid: str, req: PlaceOrderRequest) -> OrderDTO:
        self.next_oid += 1
        if req.type == "MARKET" and req.side == Side.BUY:
            assert req.quantity is not None
            self.pos_qty += req.quantity
            self.mark = Decimal("59090")
            return OrderDTO(
                orderId=self.next_oid,
                clientOrderId=req.new_client_order_id,
                symbol=req.symbol,
                side=req.side,
                type="MARKET",
                status="FILLED",
                origQty=req.quantity,
                executedQty=req.quantity,
                avgPrice=self.mark,
                price=Decimal(0),
                stopPrice=Decimal(0),
                reduceOnly=False,
                closePosition=False,
                positionSide=req.position_side,
                workingType="MARK_PRICE",
                timeInForce="GTC",
                updateTime=2000,
            )
        if req.type == "MARKET" and req.side == Side.SELL:
            assert req.quantity is not None
            self.pos_qty -= req.quantity
            return OrderDTO(
                orderId=self.next_oid,
                clientOrderId=req.new_client_order_id,
                symbol=req.symbol,
                side=req.side,
                type="MARKET",
                status="FILLED",
                origQty=req.quantity,
                executedQty=req.quantity,
                avgPrice=self.mark,
                price=Decimal(0),
                stopPrice=Decimal(0),
                reduceOnly=False,
                closePosition=False,
                positionSide=req.position_side,
                workingType="MARK_PRICE",
                timeInForce="GTC",
                updateTime=3000,
            )
        if req.type == "STOP_MARKET" and req.stop_price is not None and req.stop_price >= self.mark:
            raise AsterError(-2021, "Order would immediately trigger.", 400)
        raise AssertionError(f"Unexpected order: {req}")

    async def cancel_order(
        self,
        _aid: str,
        symbol: str,
        *,
        orig_client_order_id: str | None = None,
        order_id: int | None = None,
    ) -> OrderDTO:
        del symbol, order_id
        assert orig_client_order_id is not None
        o = self.orders.pop(orig_client_order_id)
        return o.model_copy(update={"status": "CANCELED"})

    async def max_leverage(self, _aid: str, _sym: str) -> int:
        return 100


async def _run_scalein_2021_scenario(
    tmp_path: Path,
    *,
    initial_qty: Decimal,
    existing_stop: OrderDTO | None,
) -> tuple[_ScaleIn2021Exchange, str | None]:
    db = Database(tmp_path / "e4.sqlite3")
    await db.connect()
    try:
        await db.migrate()
        accounts = AccountRepo(db)
        settings = SettingsRepo(db)
        trades = CopyTradeRepo(db)
        links = OrderLinkRepo(db)
        commands = CommandRepo(db)
        basis = SyncBasisRepo(db)
        await accounts.upsert("f1", "follower", "f1", "0x" + "11" * 20)
        await settings.upsert_policy(
            RiskPolicy(Decimal("0.01"), 100, Decimal("0.10"), True, True), "f1"
        )
        tid = await trades.open_trade("BTCUSDT", "LONG", None, direction=1)
        if initial_qty > 0:
            await basis.upsert_ref("f1", "BTCUSDT", "LONG", initial_qty)
            await basis.observe_episode_qty("f1", "BTCUSDT", "LONG", tid, initial_qty, None)

        ex = _ScaleIn2021Exchange(initial_qty=initial_qty, existing_stop=existing_stop)
        fr = FollowerRuntime(account_id="f1", client=ex, identity=None)  # type: ignore[arg-type]
        executor = Executor(lambda _: ex, commands, links, {}, settings=settings)  # type: ignore[arg-type]
        coord = Coordinator(
            followers=[fr],
            settings=settings,
            executor=executor,
            trades=trades,
            links=links,
            filters_provider=lambda: {"BTCUSDT": BTC_FILTER},
            app_flags=settings,
            symbol_whitelist=["BTCUSDT"],
            fee_buffer_pct=Decimal("0.001"),
            working_type="MARK_PRICE",
            basis=basis,
            sizing_mode="deposit_share",
            allow_naked_positions=True,
        )
        long_key = PositionKey("BTCUSDT", PosSide.LONG)
        master = MasterState(
            available_usdt=Decimal("800"),
            equity_usdt=Decimal("1000"),
            stream_is_live=True,
            positions={
                long_key: PositionState(
                    key=long_key,
                    qty=Decimal("0.150"),
                    entry_price=Decimal("59000"),
                    leverage=50,
                    mark_price=Decimal("59105"),
                    liquidation_price=Decimal("57500"),
                    margin_type="ISOLATED",
                    isolated_margin=Decimal("177"),
                    isolated_wallet=Decimal("177"),
                    deposit_share=Decimal("0.177"),
                    stop=ProtectiveOrder(
                        client_order_id="m-sl",
                        order_id=1,
                        type="STOP_MARKET",
                        side=Side.SELL,
                        stop_price=Decimal("59100"),
                        reduce_only=False,
                        close_position=True,
                        working_type="MARK_PRICE",
                    ),
                )
            },
        )
        await coord.on_master_delta(MasterDelta(frozenset({"BTCUSDT"}), master))
        degraded = await settings.get_flag("degraded_reason")
        return ex, degraded
    finally:
        await db.close()


async def test_e4_scalein_stop_2021_preserves_existing_close_position_stop(tmp_path: Path):
    # A. Existing closePosition=True working stop -> KEEP position & stop intact!
    close_pos_stop = OrderDTO(
        orderId=100,
        clientOrderId="ct-existing-stop",
        symbol="BTCUSDT",
        side=Side.SELL,
        type="STOP_MARKET",
        status="NEW",
        origQty=Decimal(0),
        executedQty=Decimal(0),
        avgPrice=Decimal(0),
        price=Decimal(0),
        stopPrice=Decimal("58000"),
        reduceOnly=True,
        closePosition=True,
        positionSide=PosSide.LONG,
        workingType="MARK_PRICE",
        timeInForce="GTC",
        updateTime=1000,
    )
    ex_keep, deg_keep = await _run_scalein_2021_scenario(
        tmp_path / "keep", initial_qty=Decimal("0.100"), existing_stop=close_pos_stop
    )
    assert ex_keep.pos_qty == Decimal("0.150")
    assert "ct-existing-stop" in ex_keep.orders
    assert "unprotected-entry-flattened" not in (deg_keep or "")

    # B. Fresh entry with NO existing stop -> STILL fail closed and flatten!
    ex_fresh, deg_fresh = await _run_scalein_2021_scenario(
        tmp_path / "fresh", initial_qty=Decimal("0"), existing_stop=None
    )
    assert ex_fresh.pos_qty == Decimal("0")
    assert deg_fresh is not None and "unprotected-entry-flattened" in deg_fresh

    # C. Fixed-qty stop covering only 0.100 out of 0.150 -> STILL fail closed and flatten!
    partial_stop = close_pos_stop.model_copy(
        update={"close_position": False, "orig_qty": Decimal("0.100"), "type": "STOP"}
    )
    ex_partial, deg_partial = await _run_scalein_2021_scenario(
        tmp_path / "partial", initial_qty=Decimal("0.100"), existing_stop=partial_stop
    )
    assert ex_partial.pos_qty == Decimal("0")
    assert deg_partial is not None and "unprotected-entry-flattened" in deg_partial


# ---------------------------------------------------------------------------
# E5: Post-open isolated margin sync (no budget starvation + effective_master_fresh)
# ---------------------------------------------------------------------------


class _PostOpenMarginExchange:
    def __init__(
        self,
        *,
        eth_qty: Decimal = Decimal(0),
        eth_wallet: Decimal = Decimal(0),
        avail: Decimal = Decimal("100"),
        slow_open_s: float = 0.0,
    ) -> None:
        self.eth_qty = eth_qty
        self.eth_wallet = eth_wallet
        self.avail = avail
        self.slow_open_s = slow_open_s
        self.margin_calls: list[tuple[str, Decimal, bool]] = []

    async def balance(self, _aid: str) -> list[BalanceDTO]:
        return [
            BalanceDTO(
                asset="USDT",
                balance=Decimal("1000"),
                crossWalletBalance=Decimal("1000"),
                availableBalance=self.avail,
                maxWithdrawAmount=self.avail,
                crossUnPnl=Decimal("0"),
            )
        ]

    async def position_risk(self, _aid: str, symbol: str | None = None) -> list[PositionDTO]:
        rows = [
            PositionDTO(
                symbol="BTCUSDT",
                positionAmt=Decimal(0),
                entryPrice=Decimal(0),
                markPrice=Decimal("50000"),
                liquidationPrice=Decimal(0),
                leverage=50,
                positionSide=PosSide.LONG,
                marginType="isolated",
                isolatedMargin=Decimal(0),
                isolatedWallet=Decimal(0),
                unRealizedProfit=Decimal(0),
            ),
            PositionDTO(
                symbol="ETHUSDT",
                positionAmt=self.eth_qty,
                entryPrice=Decimal("3000") if self.eth_qty else Decimal(0),
                markPrice=Decimal("3000"),
                liquidationPrice=Decimal("2950") if self.eth_qty else Decimal(0),
                leverage=50,
                positionSide=PosSide.LONG,
                marginType="isolated",
                isolatedMargin=self.eth_wallet,
                isolatedWallet=self.eth_wallet,
                unRealizedProfit=Decimal(0),
            ),
        ]
        return [r for r in rows if symbol is None or r.symbol == symbol]

    async def open_orders(self, _aid: str, symbol: str | None = None) -> list[OrderDTO]:
        del symbol
        return []

    async def place_order(self, _aid: str, req: PlaceOrderRequest) -> OrderDTO:
        if self.slow_open_s:
            await asyncio.sleep(self.slow_open_s)
        assert req.quantity is not None
        if req.symbol == "ETHUSDT":
            self.eth_qty += req.quantity
            self.eth_wallet = self.eth_qty * Decimal("3000") / Decimal("50")
            self.avail -= self.eth_wallet
        return OrderDTO(
            orderId=1,
            clientOrderId=req.new_client_order_id,
            symbol=req.symbol,
            side=req.side,
            type="MARKET",
            status="FILLED",
            origQty=req.quantity,
            executedQty=req.quantity,
            avgPrice=Decimal("3000"),
            price=Decimal(0),
            stopPrice=Decimal(0),
            reduceOnly=False,
            closePosition=False,
            positionSide=req.position_side,
            workingType="MARK_PRICE",
            timeInForce="GTC",
            updateTime=1000,
        )

    async def modify_position_margin(
        self, _aid: str, symbol: str, amount: Decimal, *, add: bool, position_side=None
    ) -> dict:
        del position_side
        self.margin_calls.append((symbol, amount, add))
        self.eth_wallet += amount if add else -amount
        return {"code": 200}

    async def max_leverage(self, _aid: str, _sym: str) -> int:
        return 100


async def test_e5_post_open_isolated_margin_no_starvation_and_fresh_snapshot(tmp_path: Path):
    db = Database(tmp_path / "e5.sqlite3")
    await db.connect()
    try:
        await db.migrate()
        accounts = AccountRepo(db)
        settings = SettingsRepo(db)
        trades = CopyTradeRepo(db)
        links = OrderLinkRepo(db)
        commands = CommandRepo(db)
        basis = SyncBasisRepo(db)
        await accounts.upsert("f1", "follower", "f1", "0x" + "11" * 20)
        policy = RiskPolicy(Decimal("0.01"), 100, Decimal("0.10"), True, True)
        await settings.upsert_policy(policy, "f1")

        # Case A: Flat BTCUSDT must NOT starve open ETHUSDT's +$40 ADJUST_MARGIN top-up.
        ex_a = _PostOpenMarginExchange(
            eth_qty=Decimal("1.000"), eth_wallet=Decimal("60"), avail=Decimal("100")
        )
        fr_a = FollowerRuntime(account_id="f1", client=ex_a, identity=None)  # type: ignore[arg-type]
        exec_a = Executor(lambda _: ex_a, commands, links, {}, settings=settings)  # type: ignore[arg-type]
        coord_a = Coordinator(
            followers=[fr_a],
            settings=settings,
            executor=exec_a,
            trades=trades,
            links=links,
            filters_provider=lambda: {"BTCUSDT": BTC_FILTER, "ETHUSDT": ETH_FILTER},
            app_flags=settings,
            symbol_whitelist=["BTCUSDT", "ETHUSDT"],
            fee_buffer_pct=Decimal("0.001"),
            working_type="MARK_PRICE",
            basis=basis,
            sizing_mode="deposit_share",
            allow_naked_positions=True,
        )
        btc_k = PositionKey("BTCUSDT", PosSide.LONG)
        eth_k = PositionKey("ETHUSDT", PosSide.LONG)
        await basis.upsert_ref("f1", "ETHUSDT", "LONG", Decimal("1.000"))
        actual_a = AccountState(
            account_id="f1",
            available_usdt=Decimal("100"),
            equity_usdt=Decimal("1000"),
            positions={
                eth_k: PositionState(
                    key=eth_k,
                    qty=Decimal("1.000"),
                    entry_price=Decimal("3000"),
                    leverage=50,
                    mark_price=Decimal("3000"),
                    liquidation_price=Decimal("2940"),
                    margin_type="ISOLATED",
                    isolated_margin=Decimal("60"),
                    isolated_wallet=Decimal("60"),
                )
            },
            symbol_leverages={"BTCUSDT": 50, "ETHUSDT": 50},
            symbol_margin_types={"BTCUSDT": "ISOLATED", "ETHUSDT": "ISOLATED"},
            symbol_mark_prices={"BTCUSDT": Decimal("50000"), "ETHUSDT": Decimal("3000")},
        )
        master_a = MasterState(
            available_usdt=Decimal("700"),
            equity_usdt=Decimal("1000"),
            stream_is_live=True,
            positions={
                btc_k: PositionState(
                    key=btc_k,
                    qty=Decimal("0.150"),
                    entry_price=Decimal("50000"),
                    leverage=50,
                    mark_price=Decimal("50000"),
                    liquidation_price=Decimal("49000"),
                    margin_type="ISOLATED",
                    isolated_margin=Decimal("150"),
                    isolated_wallet=Decimal("150"),
                    deposit_share=Decimal("0.15"),
                ),
                eth_k: PositionState(
                    key=eth_k,
                    qty=Decimal("1.000"),
                    entry_price=Decimal("3000"),
                    leverage=50,
                    mark_price=Decimal("3000"),
                    liquidation_price=Decimal("2900"),
                    margin_type="ISOLATED",
                    isolated_margin=Decimal("100"),
                    isolated_wallet=Decimal("100"),
                    deposit_share=Decimal("0.10"),
                ),
            },
        )
        res_a = await coord_a._sync_post_open_isolated_margin(
            fr_a, master_a, policy, master_fresh=True, actual=actual_a
        )
        assert len(res_a) == 1 and res_a[0].status == "CONFIRMED"
        assert ex_a.margin_calls == [("ETHUSDT", Decimal("40"), True)]
        assert ex_a.eth_wallet == Decimal("100")

        # Case B: Slow MARKET_OPEN exceeding stale_master_ms with master_fresh=None
        # still executes post-open ADJUST_MARGIN using effective_master_fresh!
        ex_b = _PostOpenMarginExchange(avail=Decimal("800"), slow_open_s=0.35)
        fr_b = FollowerRuntime(account_id="f1", client=ex_b, identity=None)  # type: ignore[arg-type]
        exec_b = Executor(lambda _: ex_b, commands, links, {}, settings=settings)  # type: ignore[arg-type]
        coord_b = Coordinator(
            followers=[fr_b],
            settings=settings,
            executor=exec_b,
            trades=trades,
            links=links,
            filters_provider=lambda: {"ETHUSDT": ETH_FILTER},
            app_flags=settings,
            symbol_whitelist=["ETHUSDT"],
            fee_buffer_pct=Decimal("0.001"),
            working_type="MARK_PRICE",
            basis=basis,
            stale_master_ms=300,
            sizing_mode="deposit_share",
            allow_naked_positions=True,
        )
        await basis.clear("f1", "ETHUSDT", "LONG")
        master_b = MasterState(
            available_usdt=Decimal("800"),
            equity_usdt=Decimal("1000"),
            stream_is_live=True,
            event_time=int(time.time() * 1000) - 50,
            positions={
                eth_k: PositionState(
                    key=eth_k,
                    qty=Decimal("1.000"),
                    entry_price=Decimal("3000"),
                    leverage=50,
                    mark_price=Decimal("3000"),
                    liquidation_price=Decimal("2900"),
                    margin_type="ISOLATED",
                    isolated_margin=Decimal("120"),
                    isolated_wallet=Decimal("120"),
                    deposit_share=Decimal("0.12"),
                )
            },
        )
        await coord_b.recompute_follower(
            fr_b, MasterDelta(frozenset({"ETHUSDT"}), master_b), master_fresh=None
        )
        assert ex_b.eth_qty == Decimal("1.000")
        assert ex_b.margin_calls == [("ETHUSDT", Decimal("60"), True)]
        assert ex_b.eth_wallet == Decimal("120")
    finally:
        await db.close()


# ---------------------------------------------------------------------------
# E6: Swallowed BELOW_MIN_QTY / BELOW_MIN_NOTIONAL scale-in preserves master_ref
# ---------------------------------------------------------------------------


async def test_e6_swallowed_scalein_preserves_master_ref_abs(tmp_path: Path):
    db = Database(tmp_path / "e6.sqlite3")
    await db.connect()
    try:
        await db.migrate()
        basis = SyncBasisRepo(db)
        key = PositionKey("BTCUSDT", PosSide.LONG)

        async def _run_step(
            master_qty: Decimal,
            follower_qty: Decimal,
            *,
            min_notional: Decimal = Decimal("5"),
        ) -> tuple[Decimal, Decimal, bool]:
            flt = SymbolFilters(
                symbol="BTCUSDT",
                tick_size=Decimal("0.1"),
                step_size=Decimal("0.001"),
                min_qty=Decimal("0.001"),
                max_qty=Decimal("120"),
                market_max_qty=Decimal("120"),
                min_notional=min_notional,
            )
            master = MasterState(
                available_usdt=Decimal("900"),
                equity_usdt=Decimal("1000"),
                stream_is_live=True,
                positions={
                    key: PositionState(
                        key=key,
                        qty=master_qty,
                        entry_price=Decimal("50000"),
                        leverage=50,
                        mark_price=Decimal("50000"),
                        liquidation_price=Decimal("49000"),
                        margin_type="ISOLATED",
                        isolated_margin=master_qty * Decimal("1000"),
                        isolated_wallet=master_qty * Decimal("1000"),
                        deposit_share=master_qty,
                    )
                },
            )
            actual = AccountState(
                account_id="f1",
                available_usdt=Decimal("90"),
                equity_usdt=Decimal("100"),
                positions={
                    key: PositionState(
                        key=key,
                        qty=follower_qty,
                        entry_price=Decimal("50000"),
                        leverage=50,
                        mark_price=Decimal("50000"),
                        liquidation_price=Decimal("49000"),
                        margin_type="ISOLATED",
                        isolated_margin=follower_qty * Decimal("1000"),
                        isolated_wallet=follower_qty * Decimal("1000"),
                    )
                },
                symbol_leverages={"BTCUSDT": 50},
                symbol_margin_types={"BTCUSDT": "ISOLATED"},
            )
            targets, _ = await build_targets(
                await _make_tb_ctx(master, actual, basis=basis, filters={"BTCUSDT": flt})
            )
            t = targets[0]
            await persist_refs("f1", targets, failed=False, master=master, basis=basis)
            row = await basis.get("f1", "BTCUSDT", "LONG")
            new_ref = Decimal(str(row["master_ref_abs"])) if row else Decimal(0)
            return t.qty, new_ref, t.preserve_master_ref

        # Scenario A: 0.002 BTC swallows BELOW_MIN_QTY (+0.008) -> trim back keeps 0.002.
        await basis.upsert_ref("f1", "BTCUSDT", "LONG", Decimal("0.020"))
        qty_a, ref_a, pres_a = await _run_step(Decimal("0.028"), Decimal("0.002"))
        assert qty_a == Decimal("0.002") and ref_a == Decimal("0.020") and pres_a is True
        qty_a2, ref_a2, _ = await _run_step(Decimal("0.020"), Decimal("0.002"))
        assert qty_a2 == Decimal("0.002") and ref_a2 == Decimal("0.020")

        # Scenario B: 0.001 BTC swallows BELOW_MIN_QTY -> trim back stays 0.001 (no zero_target).
        await basis.clear("f1", "BTCUSDT", "LONG")
        await basis.upsert_ref("f1", "BTCUSDT", "LONG", Decimal("0.010"))
        qty_b, ref_b, pres_b = await _run_step(Decimal("0.014"), Decimal("0.001"))
        assert qty_b == Decimal("0.001") and ref_b == Decimal("0.010") and pres_b is True
        qty_b2, _, _ = await _run_step(Decimal("0.010"), Decimal("0.001"))
        assert qty_b2 == Decimal("0.001")
        assert await basis.is_zero_target("f1", "BTCUSDT", "LONG") is False

        # Scenario C: BELOW_MIN_NOTIONAL (+0.001 BTC = $50 < min_notional $100) also preserves ref!
        await basis.clear("f1", "BTCUSDT", "LONG")
        await basis.upsert_ref("f1", "BTCUSDT", "LONG", Decimal("0.020"))
        qty_c, ref_c, pres_c = await _run_step(
            Decimal("0.030"), Decimal("0.002"), min_notional=Decimal("100")
        )
        assert qty_c == Decimal("0.002") and ref_c == Decimal("0.020") and pres_c is True
    finally:
        await db.close()


# ---------------------------------------------------------------------------
# E7: _bridge_follower_snapshot uses fr.lock and bounded snapshot_scope
# ---------------------------------------------------------------------------


class _LockSpyClient:
    def __init__(self, lock: asyncio.Lock) -> None:
        self._lock = lock
        self.calls: list[tuple[str, str | None, bool]] = []

    async def balance(self, _aid: str) -> list[BalanceDTO]:
        self.calls.append(("balance", None, self._lock.locked()))
        return [
            BalanceDTO(
                asset="USDT",
                balance=Decimal("500"),
                crossWalletBalance=Decimal("500"),
                availableBalance=Decimal("500"),
                maxWithdrawAmount=Decimal("500"),
                crossUnPnl=Decimal("0"),
            )
        ]

    async def position_risk(self, _aid: str, symbol: str | None = None) -> list[PositionDTO]:
        self.calls.append(("position_risk", symbol, self._lock.locked()))
        return [
            PositionDTO(
                symbol="BTCUSDT",
                positionAmt=Decimal("0"),
                entryPrice=Decimal("0"),
                markPrice=Decimal("55000"),
                liquidationPrice=Decimal("0"),
                leverage=20,
                positionSide=PosSide.LONG,
                marginType="isolated",
                isolatedMargin=Decimal("0"),
                isolatedWallet=Decimal("0"),
                unRealizedProfit=Decimal("0"),
            )
        ]

    async def open_orders(self, _aid: str, symbol: str | None = None) -> list[OrderDTO]:
        self.calls.append(("open_orders", symbol, self._lock.locked()))
        return []


async def test_e7_bridge_follower_snapshot_uses_lock_and_bounded_scope(tmp_path: Path):
    cfg = Settings(
        _env_file=None,
        encryption_key="01" * 32,
        db_path=tmp_path / "e7.sqlite3",
        position_mode="HEDGE",
        master_source="signal_bridge",
        sizing_mode="deposit_share",
        bridge_enabled=True,
        bridge_token="test-token-1234",
        symbol_whitelist=["BTCUSDT"],
        follower_snapshot_symbols=[],
        allow_dynamic_symbols=True,
    )
    app = App(cfg)
    await app.db.connect()
    try:
        await app.db.migrate()
        app._filters_cache = {"BTCUSDT": BTC_FILTER}
        fr = FollowerRuntime(account_id="rast-1to1", client=None, identity=None)  # type: ignore[arg-type]
        spy = _LockSpyClient(fr.lock)
        fr.client = spy  # type: ignore[assignment]
        await app.follower_registry.load_at_boot([fr])

        # 1. While fr.lock is held, _bridge_follower_snapshot(refresh=True) MUST wait.
        async with fr.lock:
            task = asyncio.create_task(app._bridge_follower_snapshot("rast-1to1", refresh=True))
            await asyncio.sleep(0.05)
            assert not task.done()
            assert spy.calls == []
            assert app.leverage.confirmed("rast-1to1", "BTCUSDT") is None

        # 2. After lock releases, it executes locked with bounded symbol scope (NEVER symbol=None)!
        snap = await asyncio.wait_for(task, timeout=2.0)
        assert snap is not None
        assert all(locked for _m, _s, locked in spy.calls)
        open_order_calls = [(m, sym) for m, sym, _ in spy.calls if m == "open_orders"]
        assert open_order_calls == [("open_orders", "BTCUSDT")]

        # 3. With wildcard whitelist '*' and flat legs, NEVER falls back to weight-40 symbol=None.
        spy.calls.clear()
        app.cfg.symbol_whitelist = ["*"]
        app._bridge_snapshot_refresh_at.clear()
        snap2 = await app._bridge_follower_snapshot("rast-1to1", refresh=True)
        assert snap2 is not None
        assert [c for c in spy.calls if c[0] == "open_orders"] == []
    finally:
        await app.http.aclose()
        await app.db.close()


# ---------------------------------------------------------------------------
# E8: Offline & scrolled frames preserve persisted alias ratios
# ---------------------------------------------------------------------------


async def test_e8_offline_and_scrolled_frames_preserve_persisted_alias_ratios(tmp_path: Path):
    db = Database(tmp_path / "e8.sqlite3")
    await db.connect()
    try:
        await db.migrate()
        trades = CopyTradeRepo(db)
        settings = SettingsRepo(db)
        aliases = parse_bridge_symbol_aliases("SP500USDT:SPYUSDT:10")
        known = {"BTCUSDT", "SPYUSDT"}

        async def _noop(_d) -> None:
            pass

        venue_mark = Decimal("600.00")  # 6030 / 600 = 10.0500

        async def mark_provider(_sym: str) -> Decimal:
            return venue_mark

        sp500_pos = {
            "symbol": "SP500USDT",
            "pos_side": "SHORT",
            "margin_type": "ISOLATED",
            "leverage": 30,
            "qty": "0.100",
            "entry_price": "6030",
            "mark_price": "6030",
            "margin_usdt": "20",
            "deposit_share": "0.10",
            "sl_price": "6130.5",
            "tp_price": "5829.0",
        }

        # Day 1: open SP500USDT SHORT -> latches 10.0500
        src1 = SignalBridgeSource(
            trades=trades,
            on_delta=_noop,
            symbol_aliases=aliases,
            known_symbols_provider=lambda: known,
            live_mark_provider=mark_provider,
            settings=settings,
        )
        await src1.apply_master_state(_bridge_frame(1, [sp500_pos], epoch="ep-day1", live=True))
        spy_key = PositionKey("SPYUSDT", PosSide.SHORT)
        sl_day1 = src1.state.positions[spy_key].stop.stop_price  # type: ignore[union-attr]
        assert await settings.get_flag(_ALIAS_RATIOS_FLAG_KEY) == '{"SPYUSDT:SHORT": "10.0500"}'

        # Restart overnight: initial offline empty frame MUST preserve ratio in SQLite
        venue_mark = Decimal("592.34")
        src2 = SignalBridgeSource(
            trades=trades,
            on_delta=_noop,
            symbol_aliases=aliases,
            known_symbols_provider=lambda: known,
            live_mark_provider=mark_provider,
            settings=settings,
        )
        await src2.apply_master_state(_bridge_frame(1, [], epoch="ep-day2", live=False))
        assert await settings.get_flag(_ALIAS_RATIOS_FLAG_KEY) == '{"SPYUSDT:SHORT": "10.0500"}'

        # Scrolled live frame where SPYUSDT is off-screen ALSO preserves ratio!
        await src2.apply_master_state(
            _bridge_frame(2, [_bridge_pos("BTCUSDT")], epoch="ep-day2", live=True, is_scrolled=True)
        )
        assert await settings.get_flag(_ALIAS_RATIOS_FLAG_KEY) == '{"SPYUSDT:SHORT": "10.0500"}'

        # Morning live frame with same SP500USDT episode keeps exact Day 1 SL!
        await src2.apply_master_state(_bridge_frame(3, [sp500_pos], epoch="ep-day2", live=True))
        sl_day2 = src2.state.positions[spy_key].stop.stop_price  # type: ignore[union-attr]
        assert sl_day2 == sl_day1

        # Unscrolled close prunes the ratio cleanly.
        await src2.apply_master_state(_bridge_frame(4, [], epoch="ep-day2", live=True))
        assert await settings.get_flag(_ALIAS_RATIOS_FLAG_KEY) == "{}"
    finally:
        await db.close()


# ---------------------------------------------------------------------------
# E9: Auto-reentry + Re-Entry Prompt coordination & partial-close + liquidation
# ---------------------------------------------------------------------------


class _PartialLiqClient:
    def __init__(self, *, partial_coid: str, liq_qty: Decimal) -> None:
        self.partial_coid = partial_coid
        self.liq_qty = liq_qty

    async def query_order(self, _aid: str, _sym: str, **_kw):
        return None

    async def all_orders(self, _aid: str, _sym: str, *, limit: int = 50) -> list[OrderDTO]:
        del limit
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
                clientOrderId=self.partial_coid,
                symbol="BTCUSDT",
                side=Side.SELL,
                type="MARKET",
                status="FILLED",
                origQty=Decimal("0.050"),
                executedQty=Decimal("0.050"),
                avgPrice=Decimal("49500"),
                price=Decimal(0),
                stopPrice=Decimal(0),
                reduceOnly=False,
                closePosition=False,
                positionSide=PosSide.LONG,
                workingType="MARK_PRICE",
                timeInForce="GTC",
                updateTime=now_ms - 2000,
            ),
            OrderDTO(
                orderId=102,
                clientOrderId="autoclose-99999",
                symbol="BTCUSDT",
                side=Side.SELL,
                type="LIQUIDATION",
                status="FILLED",
                origQty=self.liq_qty,
                executedQty=self.liq_qty,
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


async def test_e9_auto_reentry_prompt_suppression_skip_respect_and_partial_liq(tmp_path: Path):
    db = Database(tmp_path / "e9.sqlite3")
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

        # --- PART A: Prompt suppression during cooldown + respect SKIPPED ---
        t1 = await trades.open_trade("BTCUSDT", "LONG", None, direction=1)
        await basis.observe_episode_qty("f1", "BTCUSDT", "LONG", t1, Decimal("0"), None)
        await basis.mark_own_protective_filled(
            "f1", "BTCUSDT", "LONG", t1, cause="SL", evidence="ct-sl-0"
        )

        notified: list[tuple[str, str]] = []

        async def _on_notify(event) -> None:
            notified.append((event.kind, event.text))

        ex_stub = _PartialLiqClient(partial_coid="ct-close-partial", liq_qty=Decimal("0.050"))
        fr = FollowerRuntime(account_id="f1", client=ex_stub, identity=None)  # type: ignore[arg-type]
        executor = Executor(lambda _: ex_stub, commands, links, {}, settings=settings)  # type: ignore[arg-type]
        coord = Coordinator(
            followers=[fr],
            settings=settings,
            executor=executor,
            trades=trades,
            links=links,
            filters_provider=lambda: {"BTCUSDT": BTC_FILTER},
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
                    key=key,
                    qty=Decimal("0.100"),
                    entry_price=Decimal("50000"),
                    leverage=50,
                    mark_price=Decimal("50100"),
                    liquidation_price=Decimal("49000"),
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

        t0 = datetime.now(UTC)
        # During cooldown (gen=0 < cap=3): NO false REENTRY_PROMPT!
        assert (
            await coord._maybe_auto_reentry_on_stop_out(
                "f1", master, actual_flat, policy, skips, now=t0
            )
            is False
        )
        await coord._maybe_emit_reentry_prompts("f1", master, actual_flat, policy, skips, now=t0)
        assert await prompts.latest_for_leg("f1", "BTCUSDT", "LONG", t1) is None
        assert not [txt for k, txt in notified if k == "REENTRY_PROMPT"]

        # If operator explicitly SKIPPED a prompt (e.g. /reentry), auto-reentry MUST NOT override!
        manual_p, _ = await prompts.create_if_absent(
            account_id="f1",
            symbol="BTCUSDT",
            pos_side="LONG",
            trade_id=t1,
            generation=0,
            cause="SL",
            ttl_seconds=600,
            leader_entry="50000",
            leader_sl="49500",
            leader_tp=None,
            deposit_share="0.10",
            now=t0,
        )
        await prompts.consume(
            manual_p.token, user_id=12345, new_status="SKIPPED", now=t0 + timedelta(seconds=5)
        )
        assert (
            await coord._maybe_auto_reentry_on_stop_out(
                "f1", master, actual_flat, policy, skips, now=t0 + timedelta(seconds=35)
            )
            is False
        )

        # --- PART B1: Engine partial MARKET_CLOSE(0.050) + LIQUIDATION(0.050) -> LIQUIDATION ---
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
            client_lookup=lambda _: ex_stub,
        )
        obs2 = await basis.episode_observation("f1", "BTCUSDT", "LONG", t2)
        assert obs2 is not None
        assert bool(obs2["external_close_blocked"]) is False
        assert bool(obs2["own_protective_filled"]) is True
        assert obs2["own_protective_cause"] == "LIQUIDATION"

        # --- PART B2: Manual partial close (NO engine close) + LIQUIDATION(0.050) -> MANUAL ---
        await trades.close_trade(t2)
        t3 = await trades.open_trade("BTCUSDT", "LONG", None, direction=1)
        await links.add(t3, "f1", "MARKET_OPEN", "ct-open-1")
        await basis.observe_episode_qty("f1", "BTCUSDT", "LONG", t3, Decimal("0.100"), None)
        manual_client = _PartialLiqClient(partial_coid="web-manual-close", liq_qty=Decimal("0.050"))
        await observe_external_follower_closes(
            "f1",
            master,
            actual_flat,
            whitelist={"BTCUSDT"},
            basis=basis,
            trades=trades,
            commands=commands,
            links=links,
            client_lookup=lambda _: manual_client,
        )
        obs3 = await basis.episode_observation("f1", "BTCUSDT", "LONG", t3)
        assert obs3 is not None
        assert bool(obs3["external_close_blocked"]) is True
        assert bool(obs3["own_protective_filled"]) is False
    finally:
        await db.close()


# ---------------------------------------------------------------------------
# E10: Snapshot reader cancels & drains sibling tasks before unlock on failure
# ---------------------------------------------------------------------------


class _PartialFailSnapshotClient:
    def __init__(self, fr_lock: asyncio.Lock, *, fail_open_orders: bool = False) -> None:
        self.fr_lock = fr_lock
        self.fail_open_orders = fail_open_orders
        self.sibling_started = asyncio.Event()
        self.release_sibling = asyncio.Event()
        self.sibling_ran_after_unlock = False
        self.sibling_cancelled = False

    async def balance(self, _aid: str) -> list[BalanceDTO]:
        if not self.fail_open_orders:
            await self.sibling_started.wait()
            raise AsterError(-1006, "transport error", None)
        return [
            BalanceDTO(
                asset="USDT",
                balance=Decimal("500"),
                crossWalletBalance=Decimal("500"),
                availableBalance=Decimal("500"),
                maxWithdrawAmount=Decimal("500"),
                crossUnPnl=Decimal("0"),
            )
        ]

    async def position_risk(self, _aid: str, symbol: str | None = None) -> list[PositionDTO]:
        del symbol
        if self.fail_open_orders:
            return []
        self.sibling_started.set()
        try:
            await self.release_sibling.wait()
            if not self.fr_lock.locked():
                self.sibling_ran_after_unlock = True
            return []
        except asyncio.CancelledError:
            self.sibling_cancelled = True
            raise

    async def open_orders(self, _aid: str, symbol: str | None = None) -> list[OrderDTO]:
        if symbol == "BTCUSDT":
            await self.sibling_started.wait()
            raise AsterError(-1006, "openOrders boom", None)
        self.sibling_started.set()
        try:
            await self.release_sibling.wait()
            if not self.fr_lock.locked():
                self.sibling_ran_after_unlock = True
            return []
        except asyncio.CancelledError:
            self.sibling_cancelled = True
            raise


async def test_e10_snapshot_reader_cancels_siblings_before_unlock_on_error():
    # 1. balance() fails fast -> sibling position_risk() cancelled BEFORE fr.lock releases!
    lock1 = asyncio.Lock()
    client1 = _PartialFailSnapshotClient(lock1, fail_open_orders=False)
    async with lock1:
        with pytest.raises(AsterError):
            await read_follower_snapshot(
                "f1",
                client1,  # type: ignore[arg-type]
                snapshot_scope={"BTCUSDT"},
                leverage=None,
                snapshot_observer=None,
            )
    client1.release_sibling.set()
    await asyncio.sleep(0.01)
    assert client1.sibling_cancelled is True
    assert client1.sibling_ran_after_unlock is False

    # 2. Per-symbol open_orders() fails fast -> sibling open_orders() cancelled before unlock!
    lock2 = asyncio.Lock()
    client2 = _PartialFailSnapshotClient(lock2, fail_open_orders=True)
    async with lock2:
        with pytest.raises(AsterError):
            await read_follower_snapshot(
                "f1",
                client2,  # type: ignore[arg-type]
                snapshot_scope={"BTCUSDT", "ETHUSDT"},
                leverage=None,
                snapshot_observer=None,
            )
    client2.release_sibling.set()
    await asyncio.sleep(0.01)
    assert client2.sibling_cancelled is True
    assert client2.sibling_ran_after_unlock is False


# ---------------------------------------------------------------------------
# E11: CLI reconcile signal_bridge guard & network_profile.is_mainnet venue label
# ---------------------------------------------------------------------------


async def test_e11_cli_reconcile_bridge_guard_and_network_profile_venue(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
):
    cfg_bridge = Settings(
        _env_file=None,
        encryption_key="01" * 32,
        db_path=tmp_path / "e11.sqlite3",
        position_mode="HEDGE",
        master_source="signal_bridge",
        sizing_mode="deposit_share",
        bridge_enabled=True,
        bridge_token="tok-1234",
        symbol_whitelist=["BTCUSDT"],
        allow_dynamic_symbols=True,
        allow_mainnet=True,  # still pointed at Testnet URLs!
    )
    assert cfg_bridge.network_profile.is_mainnet is False

    # 1. CLI _reconcile in signal_bridge mode fails closed with code 2 (no KeyError: 'main').
    with patch.object(cli_main, "_load_settings", return_value=cfg_bridge):
        rc = await cli_main._reconcile(None)
    assert rc == 2
    assert "signal_bridge" in capsys.readouterr().err

    # 2. _bridge_follower_snapshot uses network_profile.is_mainnet, NOT raw allow_mainnet!
    app = App(cfg_bridge)
    await app.db.connect()
    try:
        await app.db.migrate()
        fr = FollowerRuntime(account_id="rast-1to1", client=None, identity=None)  # type: ignore[arg-type]
        await app.follower_registry.load_at_boot([fr])
        app.follower_snapshots.publish(
            AccountState(
                account_id="rast-1to1",
                available_usdt=Decimal("500"),
                equity_usdt=Decimal("500"),
                positions={},
            )
        )
        snap = await app._bridge_follower_snapshot("rast-1to1", refresh=False)
        assert snap is not None
        assert snap["is_mainnet"] is False
        assert snap["venue"] == "AsterDex Testnet"
    finally:
        await app.http.aclose()
        await app.db.close()
