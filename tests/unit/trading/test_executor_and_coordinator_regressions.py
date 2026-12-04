"""Regression tests for B6 (-4131), B7 (leverage/cancel UNKNOWN & dual deps), and S1 snapshots."""

from __future__ import annotations

import asyncio
from decimal import Decimal as D

import pytest

from copytradeaster.aster.models import OrderDTO
from copytradeaster.aster.shadow import ShadowExchange
from copytradeaster.aster.trading_api import AsterError
from copytradeaster.domain.models import (
    ActionKind,
    ExecutionAction,
    ExecutionPlan,
    PositionKey,
    PosSide,
    RiskPolicy,
    Side,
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
from copytradeaster.trading import coordinator as coordinator_mod
from copytradeaster.trading import executor as executor_module
from copytradeaster.trading.coordinator import Coordinator, FollowerRuntime
from copytradeaster.trading.executor import (
    PERCENT_PRICE_CODE,
    UNKNOWN_CODES,
    CommandResult,
    Executor,
    _check_action_dependencies,
    resolve_boot_unknowns,
)
from copytradeaster.trading.snapshot_reader import read_follower_snapshot
from tests.support import make_balance_dto, make_position
from tests.unit.trading._helpers import (
    cancel_action,
    close_action,
    filters_provider,
    leverage_action,
    master_state,
    open_action,
    plan_of,
)

_ORD_A = {"orderId": 101, "symbol": "BTCUSDT", "side": "SELL", "type": "MARKET", "origQty": "0.1"}
_ORD_B = {
    "avgPrice": "65000",
    "price": "0",
    "stopPrice": "0",
    "reduceOnly": True,
    "closePosition": False,
}
_ORD_C = {
    "positionSide": "BOTH",
    "workingType": "MARK_PRICE",
    "timeInForce": "GTC",
    "updateTime": 1000,
}


def _order(coid: str, *, status: str = "FILLED", executed_qty: str = "0.1", **ov) -> OrderDTO:
    return OrderDTO.model_validate(
        {
            **_ORD_A,
            **_ORD_B,
            **_ORD_C,
            "clientOrderId": coid,
            "status": status,
            "executedQty": executed_qty,
            **ov,
        }
    )


def _ex(db: Database, client) -> Executor:
    return Executor(
        lambda _a: client, CommandRepo(db), OrderLinkRepo(db), {}, settings=SettingsRepo(db)
    )


class TestB6PercentPricePolicy:
    def test_4131_is_not_in_unknown_codes(self):
        assert PERCENT_PRICE_CODE == -4131 and -4131 not in UNKNOWN_CODES

    async def test_market_open_fails_closed_on_4131_without_retry(self, db: Database):
        calls = 0

        class _Client:
            async def position_risk(self, _aid, symbol=None):
                del symbol
                return []

            async def place_order(self, _aid, _req):
                nonlocal calls
                calls += 1
                raise AsterError(-4131, "PERCENT_PRICE", http_status=400)

        plan = ExecutionPlan("f1", 1, [open_action("0.1", "ct-open", resp=False)])
        res = await _ex(db, _Client()).submit(plan)
        assert calls == 1 and res[0].status == "FAILED"

    async def test_market_close_retries_once_on_4131_then_confirms(self, db: Database, monkeypatch):
        monkeypatch.setattr(executor_module, "PERCENT_PRICE_CLOSE_RETRY_DELAY_S", 0.0)
        calls = 0

        class _Client:
            async def position_risk(self, _aid, symbol=None):
                del symbol
                return [make_position("BTCUSDT", "0.1", entry_price="65000")]

            async def place_order(self, _aid, req):
                nonlocal calls
                calls += 1
                if calls == 1:
                    raise AsterError(-4131, "PERCENT_PRICE", http_status=400)
                return _order(req.new_client_order_id, status="FILLED", executed_qty="0.1")

        act = close_action("0.1", "ct-close", position_side=None, priority=1)
        act.payload["reduceOnly"] = "true"
        res = await _ex(db, _Client()).submit(plan_of(act, account_id="f1"))
        assert calls == 2 and res[0].status == "CONFIRMED"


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
        class _Client:
            async def set_leverage(self, _aid, _sym, _lev):
                raise error

        plan = ExecutionPlan("f1", 1, [leverage_action(action_id=None, lev="5")])
        assert (await _ex(db, _Client()).submit(plan))[0].status == "UNKNOWN"

    async def test_submit_cancel_marks_unknown_on_timeout_and_boot_resolves(self, db: Database):
        class _TimeoutClient:
            async def cancel_order(self, _aid, _sym, *, orig_client_order_id):
                del orig_client_order_id
                raise TimeoutError("cancel timeout")

        cmds = CommandRepo(db)
        plan = ExecutionPlan("f1", 1, [cancel_action("ct-old-stop")])
        assert (await _ex(db, _TimeoutClient()).submit(plan))[0].status == "UNKNOWN"

        class _CanceledClient:
            async def query_order(self, _aid, _sym, *, orig_client_order_id):
                return _order(orig_client_order_id, status="CANCELED", executed_qty="0")

        rep = await resolve_boot_unknowns(lambda _a: _CanceledClient(), cmds)
        assert rep.confirmed == 1 and rep.unresolved == 0

    def test_dual_dependencies_are_checked_independently(self):
        act = ExecutionAction(
            ActionKind.CANCEL_ORDER,
            "BTCUSDT",
            {"symbol": "BTCUSDT", "origClientOrderId": "ct-old"},
            None,
            "ct-old",
            3,
            depends_on_client_order_id="ct-new-stop",
            depends_on_action_id="lev-1",
        )
        ok_coid = {"ct-new-stop": CommandResult("k1", "CONFIRMED", None)}
        assert (
            _check_action_dependencies(
                act, ok_coid, {"lev-1": CommandResult("k2", "FAILED", "err")}
            )
            == "dependency status=FAILED"
        )
        assert (
            _check_action_dependencies(
                act, ok_coid, {"lev-1": CommandResult("k2", "CONFIRMED", None)}
            )
            is None
        )


class TestS1ScopedSnapshotReader:
    async def test_fetches_position_risk_before_open_orders_and_unions_open_symbols(self):
        log: list[tuple[str, str | None]] = []

        class _ScopedClient:
            async def balance(self, _aid):
                return [make_balance_dto()]

            async def position_risk(self, _aid):
                log.append(("position_risk", None))
                return [
                    make_position(
                        "ETHUSDT",
                        "1.0",
                        entry_price="3000",
                        mark_price="3050",
                        leverage=5,
                        unrealized_profit="50",
                    )
                ]

            async def open_orders(self, _aid, symbol=None):
                log.append(("open_orders", symbol))
                await asyncio.sleep(0)
                if symbol != "ETHUSDT":
                    return []
                kw = {
                    "orderId": 7,
                    "symbol": "ETHUSDT",
                    "side": Side.SELL.value,
                    "type": "STOP_MARKET",
                }
                return [
                    _order(
                        "ct-eth-stop",
                        status="NEW",
                        origQty="1.0",
                        executedQty="0",
                        avgPrice="0",
                        stopPrice="2900",
                        updateTime=100,
                        **kw,
                    )
                ]

        state = await read_follower_snapshot(
            "f1", _ScopedClient(), snapshot_scope={"BTCUSDT"}, leverage=None, snapshot_observer=None
        )
        assert log[0] == ("position_risk", None)
        assert sorted(sym for kind, sym in log if kind == "open_orders") == ["BTCUSDT", "ETHUSDT"]
        eth = state.positions[PositionKey("ETHUSDT", PosSide.BOTH)]
        assert eth.stop is not None and eth.stop.stop_price == D("2900")


class TestMidFanoutAdmissionFailClosed:
    @pytest.mark.parametrize("trigger", ["pause_flag", "emergency_flag", "entry_admission"])
    async def test_mid_fanout_pause_or_disconnect_blocks_waiting_followers(
        self, db: Database, monkeypatch, trigger: str
    ):
        monkeypatch.setattr(coordinator_mod, "DELTA_FANOUT_CONCURRENCY", 1)
        exchange, settings, trades = (
            ShadowExchange(hedge=False, fill_price=D("65000")),
            SettingsRepo(db),
            CopyTradeRepo(db),
        )
        for aid in ("f1", "f2"):
            exchange.add_account(aid, D("1000"))
            await AccountRepo(db).upsert(aid, "follower", aid, f"shadow://{aid}")
            await settings.upsert_policy(RiskPolicy(D("0.01"), 20, D("0.01")), aid)
        await trades.open_trade("BTCUSDT", "BOTH", None, direction=1)
        admission_open = True

        class _GatingClient:
            def __init__(self, inner: ShadowExchange) -> None:
                self._inner, self._flipped = inner, False

            def __getattr__(self, name: str):
                return getattr(self._inner, name)

            async def place_order(self, aid: str, req):
                nonlocal admission_open
                res = await self._inner.place_order(aid, req)
                if aid == "f1" and not self._flipped:
                    self._flipped = True
                    if trigger == "pause_flag":
                        await settings.set_flag("allow_new_entries", "false")
                    elif trigger == "emergency_flag":
                        await settings.set_flag("emergency_active", "true")
                    else:
                        admission_open = False
                return res

        client = _GatingClient(exchange)
        rts = [FollowerRuntime(aid, client, None, execution_mode="SHADOW") for aid in ("f1", "f2")]
        coord = Coordinator(
            rts,
            settings,
            _ex(db, client),
            trades,
            OrderLinkRepo(db),
            filters_provider,
            settings,
            ["BTCUSDT"],
            D("0.001"),
            "MARK_PRICE",
            basis=SyncBasisRepo(db),
            entry_admission=lambda: admission_open,
        )
        m = master_state()
        m.positions[PositionKey("BTCUSDT")].liquidation_price = D("61750")
        await coord.on_master_delta(MasterDelta(frozenset({"BTCUSDT"}), m))
        assert (
            len(exchange.audit("f1")["positions"]) == 1 and exchange.audit("f2")["positions"] == []
        )


class TestRecomputeFollowerSnapshotScopeDefault:
    @pytest.mark.parametrize(
        ("configured_symbols", "call_scope", "expected_open_order_scopes"),
        [
            ({"SOLUSDT"}, None, ["SOLUSDT"]),
            (None, None, [None]),
            ({"SOLUSDT"}, {"BTCUSDT"}, ["BTCUSDT"]),
        ],
    )
    async def test_recompute_follower_respects_snapshot_symbols_default(
        self, db: Database, configured_symbols, call_scope, expected_open_order_scopes
    ):
        await AccountRepo(db).upsert("f1", "follower", "f1", "shadow://f1")
        settings, seen = SettingsRepo(db), []
        await settings.upsert_policy(RiskPolicy(D("0.01"), 20, D("0.05")), "f1")

        class _SpyClient:
            async def balance(self, _aid):
                return [make_balance_dto()]

            async def position_risk(self, _aid, symbol=None):
                del symbol
                return []

            async def open_orders(self, _aid, symbol=None):
                seen.append(symbol)
                return []

        client = _SpyClient()
        coord = Coordinator(
            [FollowerRuntime("f1", client, None, execution_mode="SHADOW")],
            settings,
            _ex(db, client),
            CopyTradeRepo(db),
            OrderLinkRepo(db),
            lambda: {},
            settings,
            ["SOLUSDT", "BTCUSDT"],
            D("0.001"),
            "MARK_PRICE",
            snapshot_symbols=configured_symbols,
        )
        count = await coord.recompute_follower(
            coord.followers[0],
            MasterDelta(frozenset({"*"}), MasterState()),
            snapshot_scope=call_scope,
        )
        assert count == 0 and seen == expected_open_order_scopes
        assert coord._snapshot_scope.get() == configured_symbols
