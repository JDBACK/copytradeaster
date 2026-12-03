"""Latency and concurrency tests for parallel snapshot reads and post-open reuse."""

from __future__ import annotations

import asyncio
from decimal import Decimal as D
from unittest.mock import AsyncMock

import pytest

from copytradeaster.aster.models import BalanceDTO, OrderDTO, PositionDTO
from copytradeaster.aster.shadow import ShadowExchange
from copytradeaster.domain.models import (
    PositionKey,
    PositionState,
    PosSide,
    ProtectiveOrder,
    RiskPolicy,
    Side,
    SymbolFilters,
)
from copytradeaster.master.projector import MasterDelta, MasterState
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
from copytradeaster.trading.executor import Executor
from copytradeaster.trading.snapshot_reader import read_follower_snapshot


def _usdt_balance(avail: str = "1000") -> list[BalanceDTO]:
    return [
        BalanceDTO.model_validate(
            {
                "asset": "USDT",
                "balance": avail,
                "crossWalletBalance": avail,
                "crossUnPnl": "0",
                "availableBalance": avail,
                "maxWithdrawAmount": avail,
            }
        )
    ]


def _btc_position(amt: str = "0.1", margin_type: str = "ISOLATED") -> list[PositionDTO]:
    return [
        PositionDTO.model_validate(
            {
                "symbol": "BTCUSDT",
                "positionAmt": amt,
                "entryPrice": "60000",
                "markPrice": "60100",
                "leverage": 20,
                "liquidationPrice": "57000",
                "marginType": margin_type,
                "positionSide": "LONG",
                "unRealizedProfit": "10",
                "isolatedMargin": "310",
                "isolatedWallet": "300",
            }
        )
    ]


class TestParallelSnapshotReader:
    async def test_balance_and_position_risk_overlap_and_precede_open_orders(self) -> None:
        """balance() and position_risk() overlap, strictly before scoped open_orders()."""
        both_in_flight = asyncio.Event()
        in_flight: set[str] = set()
        events: list[str] = []

        class _ConcurrentClient:
            async def balance(self, _account_id: str) -> list[BalanceDTO]:
                events.append("balance:start")
                in_flight.add("balance")
                if "position_risk" in in_flight:
                    both_in_flight.set()
                await asyncio.wait_for(both_in_flight.wait(), timeout=1.0)
                in_flight.discard("balance")
                events.append("balance:end")
                return _usdt_balance("1000")

            async def position_risk(self, _account_id: str) -> list[PositionDTO]:
                events.append("position_risk:start")
                in_flight.add("position_risk")
                if "balance" in in_flight:
                    both_in_flight.set()
                await asyncio.wait_for(both_in_flight.wait(), timeout=1.0)
                in_flight.discard("position_risk")
                events.append("position_risk:end")
                return _btc_position("0.1")

            async def open_orders(
                self, _account_id: str, symbol: str | None = None
            ) -> list[OrderDTO]:
                # Must only start after position_risk() has completed.
                assert "position_risk:end" in events
                events.append(f"open_orders:{symbol}")
                return []

        state = await read_follower_snapshot(
            "f1",
            _ConcurrentClient(),  # type: ignore[arg-type]
            snapshot_scope={"ETHUSDT"},
            leverage=None,
            snapshot_observer=None,
        )
        assert both_in_flight.is_set()
        assert state.available_usdt == D("1000")
        assert PositionKey("BTCUSDT", PosSide.LONG) in state.positions
        # Requested scope (ETHUSDT) and open position (BTCUSDT) run after position_risk.
        assert sorted(e for e in events if e.startswith("open_orders:")) == [
            "open_orders:BTCUSDT",
            "open_orders:ETHUSDT",
        ]

    async def test_parallel_read_fails_closed_when_either_call_raises(self) -> None:
        """An error in concurrent balance() or position_risk() aborts snapshot fail-closed."""

        class _FailingClient:
            async def balance(self, _account_id: str) -> list[BalanceDTO]:
                await asyncio.sleep(0.01)
                return _usdt_balance("1000")

            async def position_risk(self, _account_id: str) -> list[PositionDTO]:
                raise RuntimeError("positionRisk transport error")

            async def open_orders(self, _account_id: str, symbol: str | None = None) -> list:
                raise AssertionError("open_orders must not run after position_risk failure")

        with pytest.raises(RuntimeError, match="positionRisk transport error"):
            await read_follower_snapshot(
                "f1",
                _FailingClient(),  # type: ignore[arg-type]
                snapshot_scope={"BTCUSDT"},
                leverage=None,
                snapshot_observer=None,
            )


@pytest.fixture
async def db(tmp_path):
    database = Database(tmp_path / "test.sqlite3")
    await database.connect()
    await database.migrate()
    try:
        yield database
    finally:
        await database.close()


class TestDepositSharePostOpenSnapshotReuse:
    async def test_deposit_share_open_reuses_post_converge_snapshot_when_no_margin_topup(
        self, db: Database
    ) -> None:
        """Without ADJUST_MARGIN, coordinator skips the 2 redundant post-converge snapshots."""
        exchange = ShadowExchange(hedge=True, fill_price=D("60000"))
        exchange.add_account("f1", D("1000"))
        await AccountRepo(db).upsert("f1", "follower", "f1", "shadow://f1")
        await SettingsRepo(db).upsert_policy(
            RiskPolicy(D("0.01"), 50, D("0.95"), allow_new_entries=True, enabled=True),
            "f1",
        )
        trades = CopyTradeRepo(db)
        await trades.open_trade("BTCUSDT", "LONG", None, direction=1)

        filters = {
            "BTCUSDT": SymbolFilters(
                symbol="BTCUSDT",
                tick_size=D("0.1"),
                step_size=D("0.001"),
                min_qty=D("0.001"),
                max_qty=D("100"),
                market_max_qty=D("100"),
                min_notional=D("5"),
            )
        }
        locks = {"f1": asyncio.Lock()}
        executor = Executor(
            clients=lambda _aid: exchange,  # type: ignore[arg-type]
            commands=CommandRepo(db),
            links=OrderLinkRepo(db),
            locks=locks,
            settings=SettingsRepo(db),
        )
        coord = Coordinator(
            followers=[FollowerRuntime(account_id="f1", client=exchange, identity=object())],  # type: ignore[arg-type]
            settings=SettingsRepo(db),
            executor=executor,
            trades=trades,
            links=OrderLinkRepo(db),
            filters_provider=lambda: filters,
            app_flags=SettingsRepo(db),
            symbol_whitelist=["BTCUSDT"],
            fee_buffer_pct=D("0.001"),
            working_type="MARK_PRICE",
            basis=SyncBasisRepo(db),
            sizing_mode="deposit_share",
            allow_naked_positions=True,
        )

        snapshot_calls = 0
        orig_snapshot = coord._snapshot

        async def _counted_snapshot(fr: FollowerRuntime):
            nonlocal snapshot_calls
            snapshot_calls += 1
            return await orig_snapshot(fr)

        coord._snapshot = _counted_snapshot  # type: ignore[method-assign]

        key = PositionKey("BTCUSDT", PosSide.LONG)
        # Leader holds exact initial margin at 20X so follower opens 0.016 BTC at 20X (~$48 margin)
        # matching exact quantized qty*entry/lev and ADJUST_MARGIN is NOT emitted.
        master_pos = PositionState(
            key=key,
            qty=D("0.016"),
            entry_price=D("60000"),
            leverage=20,
            mark_price=D("60000"),
            liquidation_price=D("57300"),
            margin_type="ISOLATED",
            isolated_margin=D("48"),
            isolated_wallet=D("48"),
            deposit_share=D("0.048"),
            stop=ProtectiveOrder(
                client_order_id="m-sl",
                order_id=1,
                type="STOP_MARKET",
                side=Side.SELL,
                stop_price=D("58500"),
                reduce_only=False,
                close_position=True,
                working_type="MARK_PRICE",
            ),
        )
        master = MasterState(
            positions={key: master_pos},
            equity_usdt=D("1000"),
            event_time=0,
            stream_is_live=True,
        )
        await coord.on_master_delta(MasterDelta(frozenset({"BTCUSDT"}), master))

        # Verify the position & stop actually opened on the exchange, and that only 2 snapshots ran:
        # 1) Pre-flight initial snapshot
        # 2) Post-fill converge snapshot (reused by both _sync_post_open_isolated_margin
        #    and _report_post_open_deposit_share_liquidation because no ADJUST_MARGIN fired).
        # Previously this took 4 snapshots (2 redundant).
        pos_rows = await exchange.position_risk("f1")
        assert any(p.symbol == "BTCUSDT" and p.position_amt == D("0.016") for p in pos_rows)
        open_orders = await exchange.open_orders("f1", symbol="BTCUSDT")
        assert any(o.type == "STOP_MARKET" for o in open_orders)
        assert snapshot_calls == 2

    async def test_deposit_share_open_refetches_liquidation_snapshot_after_adjust_margin(
        self, db: Database
    ) -> None:
        """When ADJUST_MARGIN submits, liquidation reporting MUST fetch a fresh snapshot."""
        exchange = ShadowExchange(hedge=True, fill_price=D("60000"))
        exchange.add_account("f1", D("1000"))
        await AccountRepo(db).upsert("f1", "follower", "f1", "shadow://f1")
        await SettingsRepo(db).upsert_policy(
            RiskPolicy(D("0.01"), 50, D("0.95"), allow_new_entries=True, enabled=True),
            "f1",
        )
        trades = CopyTradeRepo(db)
        await trades.open_trade("BTCUSDT", "LONG", None, direction=1)

        filters = {
            "BTCUSDT": SymbolFilters(
                symbol="BTCUSDT",
                tick_size=D("0.1"),
                step_size=D("0.001"),
                min_qty=D("0.001"),
                max_qty=D("100"),
                market_max_qty=D("100"),
                min_notional=D("5"),
            )
        }
        locks = {"f1": asyncio.Lock()}
        executor = Executor(
            clients=lambda _aid: exchange,  # type: ignore[arg-type]
            commands=CommandRepo(db),
            links=OrderLinkRepo(db),
            locks=locks,
            settings=SettingsRepo(db),
        )
        coord = Coordinator(
            followers=[FollowerRuntime(account_id="f1", client=exchange, identity=object())],  # type: ignore[arg-type]
            settings=SettingsRepo(db),
            executor=executor,
            trades=trades,
            links=OrderLinkRepo(db),
            filters_provider=lambda: filters,
            app_flags=SettingsRepo(db),
            symbol_whitelist=["BTCUSDT"],
            fee_buffer_pct=D("0.001"),
            working_type="MARK_PRICE",
            basis=SyncBasisRepo(db),
            sizing_mode="deposit_share",
            allow_naked_positions=True,
        )

        # Spy on liquidation helper to verify verified=None when margin_results is non-empty.
        seen_verified_args: list[object] = []
        orig_report = coord._report_post_open_deposit_share_liquidation

        async def _spy_report(fr, master, opened_keys, *, active_trade_cache=None, verified=None):
            seen_verified_args.append(verified)
            return await orig_report(
                fr, master, opened_keys, active_trade_cache=active_trade_cache, verified=verified
            )

        coord._report_post_open_deposit_share_liquidation = _spy_report  # type: ignore[method-assign]
        # Force _sync_post_open_isolated_margin to return a non-empty margin_results list
        coord._sync_post_open_isolated_margin = AsyncMock(return_value=[object()])  # type: ignore[method-assign]

        key = PositionKey("BTCUSDT", PosSide.LONG)
        master_pos = PositionState(
            key=key,
            qty=D("0.016"),
            entry_price=D("60000"),
            leverage=20,
            mark_price=D("60000"),
            liquidation_price=D("57300"),
            margin_type="ISOLATED",
            isolated_margin=D("80"),
            isolated_wallet=D("80"),
            deposit_share=D("0.08"),
            stop=ProtectiveOrder(
                client_order_id="m-sl",
                order_id=1,
                type="STOP_MARKET",
                side=Side.SELL,
                stop_price=D("58500"),
                reduce_only=False,
                close_position=True,
                working_type="MARK_PRICE",
            ),
        )
        master = MasterState(
            positions={key: master_pos},
            equity_usdt=D("1000"),
            event_time=0,
            stream_is_live=True,
        )
        await coord.on_master_delta(MasterDelta(frozenset({"BTCUSDT"}), master))

        assert seen_verified_args == [None]


def test_bridge_keepalive_timeout_covers_publisher_25s_pool() -> None:
    from copytradeaster.bridge.server import BRIDGE_KEEPALIVE_TIMEOUT_S

    assert BRIDGE_KEEPALIVE_TIMEOUT_S >= 30.0
