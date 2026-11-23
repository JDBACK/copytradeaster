"""Regression tests for B6 (-4131), B7 (leverage/cancel UNKNOWN & dual deps), and S1 snapshots."""

from __future__ import annotations

import asyncio
from decimal import Decimal as D
from pathlib import Path

import pytest

from copytradeaster.aster.models import BalanceDTO, OrderDTO, PositionDTO
from copytradeaster.aster.trading_api import AsterError
from copytradeaster.domain.models import (
    ActionKind,
    ExecutionAction,
    ExecutionPlan,
    PositionKey,
    PosSide,
    Side,
)
from copytradeaster.storage.database import Database
from copytradeaster.storage.repositories import CommandRepo, OrderLinkRepo, SettingsRepo
from copytradeaster.trading import executor as executor_module
from copytradeaster.trading.executor import (
    PERCENT_PRICE_CODE,
    UNKNOWN_CODES,
    CommandResult,
    Executor,
    _check_action_dependencies,
    resolve_boot_unknowns,
)
from copytradeaster.trading.snapshot_reader import read_follower_snapshot


@pytest.fixture
async def db(tmp_path: Path):
    d = Database(tmp_path / "exec_reg.sqlite3")
    await d.connect()
    await d.migrate()
    yield d
    await d.close()


def _order(coid: str, *, status: str = "FILLED", executed_qty: str = "0.1") -> OrderDTO:
    return OrderDTO.model_validate(
        {
            "orderId": 101,
            "clientOrderId": coid,
            "symbol": "BTCUSDT",
            "side": "SELL",
            "type": "MARKET",
            "status": status,
            "origQty": "0.1",
            "executedQty": executed_qty,
            "avgPrice": "65000",
            "price": "0",
            "stopPrice": "0",
            "reduceOnly": True,
            "closePosition": False,
            "positionSide": "BOTH",
            "workingType": "MARK_PRICE",
            "timeInForce": "GTC",
            "updateTime": 1000,
        }
    )


class TestB6PercentPricePolicy:
    def test_4131_is_not_in_unknown_codes(self):
        assert PERCENT_PRICE_CODE == -4131
        assert -4131 not in UNKNOWN_CODES

    async def test_market_open_fails_closed_on_4131_without_retry(self, db: Database):
        calls = 0

        class Client:
            async def position_risk(self, _aid: str, symbol: str | None = None):
                return []

            async def place_order(self, _aid: str, _req):
                nonlocal calls
                calls += 1
                raise AsterError(-4131, "PERCENT_PRICE", http_status=400)

        ex = Executor(
            lambda _a: Client(),  # type: ignore[arg-type,return-value]
            CommandRepo(db),
            OrderLinkRepo(db),
            {},
            settings=SettingsRepo(db),
        )
        plan = ExecutionPlan(
            account_id="f1",
            trade_id=1,
            actions=[
                ExecutionAction(
                    kind=ActionKind.MARKET_OPEN,
                    symbol="BTCUSDT",
                    payload={
                        "symbol": "BTCUSDT",
                        "side": "BUY",
                        "type": "MARKET",
                        "quantity": "0.1",
                    },
                    client_order_id="ct-open",
                    replaces_client_order_id=None,
                    priority=1,
                )
            ],
        )
        res = await ex.submit(plan)
        assert calls == 1
        assert res[0].status == "FAILED"

    async def test_market_close_retries_once_on_4131_then_confirms(self, db: Database, monkeypatch):
        monkeypatch.setattr(executor_module, "PERCENT_PRICE_CLOSE_RETRY_DELAY_S", 0.0)
        calls = 0

        class Client:
            async def position_risk(self, _aid: str, symbol: str | None = None):
                return [
                    PositionDTO.model_validate(
                        {
                            "symbol": "BTCUSDT",
                            "positionAmt": "0.1",
                            "entryPrice": "65000",
                            "markPrice": "65000",
                            "leverage": 3,
                            "liquidationPrice": "0",
                            "marginType": "CROSSED",
                            "positionSide": "BOTH",
                            "unRealizedProfit": "0",
                        }
                    )
                ]

            async def place_order(self, _aid: str, req):
                nonlocal calls
                calls += 1
                if calls == 1:
                    raise AsterError(-4131, "PERCENT_PRICE", http_status=400)
                return _order(req.new_client_order_id, status="FILLED", executed_qty="0.1")

        ex = Executor(
            lambda _a: Client(),  # type: ignore[arg-type,return-value]
            CommandRepo(db),
            OrderLinkRepo(db),
            {},
            settings=SettingsRepo(db),
        )
        plan = ExecutionPlan(
            account_id="f1",
            trade_id=None,
            actions=[
                ExecutionAction(
                    kind=ActionKind.MARKET_CLOSE,
                    symbol="BTCUSDT",
                    payload={
                        "symbol": "BTCUSDT",
                        "side": "SELL",
                        "type": "MARKET",
                        "quantity": "0.1",
                        "reduceOnly": "true",
                    },
                    client_order_id="ct-close",
                    replaces_client_order_id=None,
                    priority=1,
                )
            ],
        )
        res = await ex.submit(plan)
        assert calls == 2
        assert res[0].status == "CONFIRMED"


class TestB7UnknownsAndDualDependencies:
    @pytest.mark.parametrize(
        "error",
        [
            AsterError(-1000, "unknown", http_status=500),
            AsterError(0, "bad gateway", http_status=503),
            TimeoutError("socket timeout"),
            OSError("connection reset"),
        ],
    )
    async def test_submit_leverage_marks_unknown_on_ambiguous_errors(
        self, db: Database, error: BaseException
    ):
        class Client:
            async def set_leverage(self, _aid: str, _sym: str, _lev: int):
                raise error

        ex = Executor(
            lambda _a: Client(),  # type: ignore[arg-type,return-value]
            CommandRepo(db),
            OrderLinkRepo(db),
            {},
            settings=SettingsRepo(db),
        )
        plan = ExecutionPlan(
            account_id="f1",
            trade_id=1,
            actions=[
                ExecutionAction(
                    kind=ActionKind.SET_LEVERAGE,
                    symbol="BTCUSDT",
                    payload={"symbol": "BTCUSDT", "leverage": 5},
                    client_order_id=None,
                    replaces_client_order_id=None,
                    priority=1,
                )
            ],
        )
        res = await ex.submit(plan)
        assert res[0].status == "UNKNOWN"

    async def test_submit_cancel_marks_unknown_on_timeout_and_boot_resolves(self, db: Database):
        class TimeoutClient:
            async def cancel_order(self, _aid: str, _sym: str, *, orig_client_order_id: str):
                raise TimeoutError("cancel timeout")

        cmds = CommandRepo(db)
        ex = Executor(
            lambda _a: TimeoutClient(),  # type: ignore[arg-type,return-value]
            cmds,
            OrderLinkRepo(db),
            {},
            settings=SettingsRepo(db),
        )
        plan = ExecutionPlan(
            account_id="f1",
            trade_id=1,
            actions=[
                ExecutionAction(
                    kind=ActionKind.CANCEL_ORDER,
                    symbol="BTCUSDT",
                    payload={"symbol": "BTCUSDT", "origClientOrderId": "ct-old-stop"},
                    client_order_id=None,
                    replaces_client_order_id="ct-old-stop",
                    priority=1,
                )
            ],
        )
        res = await ex.submit(plan)
        assert res[0].status == "UNKNOWN"

        # Exchange reports the order is already CANCELED -> boot resolves CONFIRMED.
        class CanceledQueryClient:
            async def query_order(self, _aid: str, _sym: str, *, orig_client_order_id: str):
                return _order(orig_client_order_id, status="CANCELED", executed_qty="0")

        report = await resolve_boot_unknowns(lambda _a: CanceledQueryClient(), cmds)  # type: ignore[arg-type]
        assert report.confirmed == 1
        assert report.unresolved == 0

    def test_dual_dependencies_are_checked_independently(self):
        action = ExecutionAction(
            kind=ActionKind.CANCEL_ORDER,
            symbol="BTCUSDT",
            payload={"symbol": "BTCUSDT", "origClientOrderId": "ct-old"},
            client_order_id=None,
            replaces_client_order_id="ct-old",
            priority=3,
            depends_on_client_order_id="ct-new-stop",
            depends_on_action_id="lev-1",
        )
        # First dependency CONFIRMED, second FAILED -> MUST be blocked!
        blocked = _check_action_dependencies(
            action,
            {"ct-new-stop": CommandResult("k1", "CONFIRMED", None)},
            {"lev-1": CommandResult("k2", "FAILED", "err")},
        )
        assert blocked == "dependency status=FAILED"
        # Both CONFIRMED -> allowed!
        ok = _check_action_dependencies(
            action,
            {"ct-new-stop": CommandResult("k1", "CONFIRMED", None)},
            {"lev-1": CommandResult("k2", "CONFIRMED", None)},
        )
        assert ok is None


class TestS1ScopedSnapshotReader:
    async def test_fetches_position_risk_before_open_orders_and_unions_open_symbols(self):
        call_log: list[tuple[str, str | None]] = []

        class ScopedClient:
            async def balance(self, _aid: str):
                return [
                    BalanceDTO.model_validate(
                        {
                            "asset": "USDT",
                            "balance": "1000",
                            "crossWalletBalance": "1000",
                            "crossUnPnl": "0",
                            "availableBalance": "1000",
                            "maxWithdrawAmount": "1000",
                        }
                    )
                ]

            async def position_risk(self, _aid: str):
                call_log.append(("position_risk", None))
                return [
                    PositionDTO.model_validate(
                        {
                            "symbol": "ETHUSDT",
                            "positionAmt": "1.0",
                            "entryPrice": "3000",
                            "markPrice": "3050",
                            "leverage": 5,
                            "liquidationPrice": "0",
                            "marginType": "CROSSED",
                            "positionSide": "BOTH",
                            "unRealizedProfit": "50",
                        }
                    )
                ]

            async def open_orders(self, _aid: str, symbol: str | None = None):
                call_log.append(("open_orders", symbol))
                await asyncio.sleep(0)
                if symbol == "ETHUSDT":
                    return [
                        OrderDTO.model_validate(
                            {
                                "orderId": 7,
                                "clientOrderId": "ct-eth-stop",
                                "symbol": "ETHUSDT",
                                "side": Side.SELL.value,
                                "type": "STOP_MARKET",
                                "status": "NEW",
                                "origQty": "1.0",
                                "executedQty": "0",
                                "avgPrice": "0",
                                "price": "0",
                                "stopPrice": "2900",
                                "reduceOnly": True,
                                "closePosition": False,
                                "positionSide": "BOTH",
                                "workingType": "MARK_PRICE",
                                "timeInForce": "GTC",
                                "updateTime": 100,
                            }
                        )
                    ]
                return []

        state = await read_follower_snapshot(
            "f1",
            ScopedClient(),  # type: ignore[arg-type]
            snapshot_scope={"BTCUSDT"},
            leverage=None,
            snapshot_observer=None,
        )
        assert call_log[0] == ("position_risk", None)
        assert sorted(sym for kind, sym in call_log if kind == "open_orders") == [
            "BTCUSDT",
            "ETHUSDT",
        ]
        # Unrelated open ETH position keeps its stop visible even when delta scope was BTCUSDT!
        eth_pos = state.positions[PositionKey("ETHUSDT", PosSide.BOTH)]
        assert eth_pos.stop is not None
        assert eth_pos.stop.stop_price == D("2900")
