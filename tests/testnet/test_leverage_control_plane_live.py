"""Signed live leverage control-plane coverage on testnet wallets."""

from __future__ import annotations

import asyncio
import contextlib
import itertools
import time
from decimal import ROUND_FLOOR
from decimal import Decimal as D
from pathlib import Path

import httpx
import pytest

from copytradeaster.aster.rate_limits import RateLimits
from copytradeaster.aster.trading_api import AsterClient, PlaceOrderRequest
from copytradeaster.config import Settings
from copytradeaster.credentials.service import SqliteCredentials
from copytradeaster.domain.models import (
    ActionKind,
    ExecutionAction,
    ExecutionPlan,
    PosSide,
    RiskPolicy,
    Side,
    SkipReason,
)
from copytradeaster.master.projector import MasterDelta, MasterProjector
from copytradeaster.storage.database import Database
from copytradeaster.storage.repositories import (
    CommandRepo,
    CopyTradeRepo,
    MasterEventRepo,
    NonceStore,
    OrderLinkRepo,
    SettingsRepo,
    SyncBasisRepo,
)
from copytradeaster.trading.coordinator import Coordinator, FollowerRuntime
from copytradeaster.trading.executor import Executor
from copytradeaster.trading.leverage import CandidateLeverage, LeverageManager
from copytradeaster.trading.planner import _order_payload
from tests.testnet.support.live_acceptance import flatten, place, wait_flat, wait_qty
from tests.testnet.support.live_matrix import symbol_qty, wait_for

pytestmark = pytest.mark.testnet

SYMBOL, FOLLOWER, QTY = "BTCUSDT", "copyc1", D("0.002")
_event_ids = itertools.count(int(time.time() * 1000))


def _snap(value: D, tick: D) -> D:
    return (value / tick).to_integral_value(rounding=ROUND_FLOOR) * tick


async def _flatten_strict(client: AsterClient, account_id: str, prefix: str) -> None:
    for attempt in range(6):
        await flatten(client, account_id, False, f"{prefix}-{attempt}", symbol=SYMBOL)
        rows = await client.position_risk(account_id, SYMBOL)
        if sum((abs(p.position_amt) for p in rows), D(0)) == 0 and not await client.open_orders(
            account_id, symbol=SYMBOL
        ):
            return
        await asyncio.sleep(0.7)
    raise AssertionError(f"{account_id} failed to flatten on {SYMBOL}")


async def _wait_open(client: AsterClient, timeout_s: float, what: str) -> D:
    return await wait_qty(
        client, FOLLOWER, lambda q: q != 0, timeout_s=timeout_s, interval_s=0.5, what=what
    )


async def _wait_cond_count(client: AsterClient, expected: int, timeout_s: float, what: str) -> int:
    conds = {"STOP_MARKET", "STOP", "TAKE_PROFIT_MARKET", "TAKE_PROFIT"}

    async def matches() -> bool:
        orders = await client.open_orders(FOLLOWER, symbol=SYMBOL)
        return len([o for o in orders if o.type in conds]) == expected

    await wait_for(matches, timeout_s, what, interval=0.5)
    return expected


async def _follower_leverage(client: AsterClient) -> int | None:
    for p in await client.position_risk(FOLLOWER, SYMBOL):
        if p.symbol == SYMBOL and p.leverage > 0:
            return int(p.leverage)
    return None


def _master_trade_event(qty: D, price: D, side: str = "BUY") -> dict:
    e, q, p = next(_event_ids), str(qty), str(price)
    o = {"s": SYMBOL, "c": f"lev-m-{e}", "S": side, "o": "MARKET", "q": q, "p": "0", "ap": p}
    o |= {"sp": "0", "x": "TRADE", "X": "FILLED", "i": e, "l": q, "z": q, "L": p}
    o |= {"N": "USDT", "n": "0", "R": False, "wt": "MARK_PRICE", "ps": "BOTH", "rp": "0"}
    return {"e": "ORDER_TRADE_UPDATE", "E": e, "T": e, "o": o}


async def _master_open_long(client: AsterClient, projector: MasterProjector, qty: D) -> None:
    rows = await client.position_risk("main", SYMBOL)
    mark = D(str(rows[0].mark_price)) if rows and rows[0].mark_price else D("65000")
    stamp = int(time.time() * 1000)
    order = await place(
        client,
        "main",
        PlaceOrderRequest(
            SYMBOL,
            Side.BUY,
            "MARKET",
            qty,
            position_side=PosSide.BOTH,
            new_order_resp_type="RESULT",
            new_client_order_id=f"lev-m-{stamp}"[:36],
        ),
    )
    stop_price = _snap(mark * D("0.98"), D("0.10"))
    await place(
        client,
        "main",
        PlaceOrderRequest(
            SYMBOL,
            Side.SELL,
            "STOP_MARKET",
            qty,
            stop_price=stop_price,
            reduce_only=True,
            working_type="MARK_PRICE",
            position_side=PosSide.BOTH,
            new_client_order_id=f"lev-ms-{stamp}"[:36],
        ),
    )
    await projector.apply_raw(_master_trade_event(qty, order.avg_price or mark))


def _lev_plan(
    leverage: str,
    kind: ActionKind,
    side: Side,
    qty: D,
    coid: str,
    *,
    action_id: str = "leverage:BTCUSDT",
    depends: bool = True,
) -> ExecutionPlan:
    closing = kind == ActionKind.MARKET_CLOSE
    payload = _order_payload(SYMBOL, side, "MARKET", qty, PosSide.BOTH, closing=closing)
    a0 = ExecutionAction(
        ActionKind.SET_LEVERAGE,
        SYMBOL,
        {"symbol": SYMBOL, "leverage": leverage},
        None,
        None,
        0,
        action_id=action_id,
    )
    a1 = ExecutionAction(
        kind,
        SYMBOL,
        payload,
        coid[:36],
        None,
        1,
        depends_on_action_id=action_id if depends else None,
    )
    return ExecutionPlan(FOLLOWER, None, [a0, a1])


@pytest.fixture
async def lev_stack(tmp_path: Path):
    settings = Settings()
    if "testnet" not in settings.rest_base_url.lower():
        pytest.fail(f"signed tests are restricted to testnet, got {settings.rest_base_url!r}")
    async with (
        Database(settings.db_path) as db_main,
        Database(tmp_path / "engine.sqlite") as db,
        httpx.AsyncClient(timeout=httpx.Timeout(15.0)) as http,
    ):
        await db_main.migrate()
        creds = SqliteCredentials(db_main, settings.encryption_key_bytes())
        await creds.load()
        if {"main", FOLLOWER} - set(creds.account_ids()):
            pytest.skip("need main + copyc1 imported - run import-wallet first")
        await db.migrate()
        for acc in await db_main.fetchall("SELECT id, role, label, user_address FROM accounts"):
            await db.execute_write(
                "INSERT OR IGNORE INTO accounts(id, role, label, user_address) VALUES (?,?,?,?)",
                (
                    acc["id"],
                    acc["role"],
                    f"{acc['label']} (isolated)",
                    f"{acc['user_address']}-isolated",
                ),
            )
        limiter = RateLimits(
            settings.weight_limit_per_min,
            settings.orders_limit_per_min,
            settings.orders_limit_per_10s,
        )
        client = AsterClient(
            http, settings.rest_base_url, limiter, creds, creds, NonceStore(db_main)
        )
        orig_m = await client.get_position_mode("main")
        orig_f = await client.get_position_mode(FOLLOWER)
        orig_lev: int | None = None
        try:
            for aid, hedge, tag in (
                ("main", orig_m, "lev-setup-m"),
                (FOLLOWER, orig_f, "lev-setup-f"),
            ):
                if hedge:
                    await client.set_position_mode(aid, False)
                await _flatten_strict(client, aid, tag)
            orig_lev = await _follower_leverage(client)

            filters_cache = (await client.exchange_info(force=True)).tradable_filters()
            srepo = SettingsRepo(db)
            await srepo.set_flags({"allow_new_entries": "true", "emergency_active": "false"})
            await srepo.upsert_policy(RiskPolicy(D("0.01"), 20, D("1")), FOLLOWER)
            fr = FollowerRuntime(FOLLOWER, client, None)
            executor = Executor(
                lambda _aid: client, CommandRepo(db), OrderLinkRepo(db), {}, settings=srepo
            )
            manager = LeverageManager(
                client_for=lambda _aid: client,
                symbols=[SYMBOL],
                accounts=lambda: [FOLLOWER],
                catalog_account="main",
                concurrency=2,
                pacing_s=0.05,
                maintenance_interval_s=0.5,
            )
            coordinator = Coordinator(
                [fr],
                srepo,
                executor,
                CopyTradeRepo(db),
                OrderLinkRepo(db),
                lambda: filters_cache,
                app_flags=srepo,
                symbol_whitelist=[SYMBOL],
                fee_buffer_pct=D("0.001"),
                working_type="MARK_PRICE",
                basis=SyncBasisRepo(db),
                leverage=manager,
            )
            projector = MasterProjector(
                MasterEventRepo(db),
                CopyTradeRepo(db),
                OrderLinkRepo(db),
                srepo,
                coordinator.on_master_delta,
            )
            yield {
                "settings": settings,
                "db": db,
                "client": client,
                "coordinator": coordinator,
                "executor": executor,
                "projector": projector,
                "manager": manager,
                "fr": fr,
                "policy": await srepo.get_policy(FOLLOWER),
                "filters": filters_cache[SYMBOL],
                "original_follower_leverage": orig_lev,
            }
        finally:
            for aid, tag in (("main", "lev-tear-m"), (FOLLOWER, "lev-tear-f")):
                with contextlib.suppress(Exception):
                    await _flatten_strict(client, aid, tag)
            if orig_lev is not None:
                with contextlib.suppress(Exception):
                    await client.set_leverage(FOLLOWER, SYMBOL, orig_lev)
            for aid, hedge in (("main", orig_m), (FOLLOWER, orig_f)):
                if hedge:
                    with contextlib.suppress(Exception):
                        await client.set_position_mode(aid, True)


async def _drive(stack: dict) -> None:
    await stack["projector"].rebuild_full(stack["client"], "main")
    await stack["coordinator"].recompute_follower(
        stack["fr"], MasterDelta(frozenset({SYMBOL}), stack["projector"].state)
    )


async def test_overbracket_candidate_preserves_signed_effective_leverage(lev_stack):
    client, manager = lev_stack["client"], lev_stack["manager"]
    await manager.refresh_catalog()
    base = manager._candidate[SYMBOL]
    assert base.leverage > 0
    effective_before = await _follower_leverage(client)
    assert effective_before is not None and effective_before > 0
    manager._candidate[SYMBOL] = CandidateLeverage(
        999, observed_at=base.observed_at, revision=manager._next_revision()
    )

    assert await manager.prepare_symbol(FOLLOWER, SYMBOL) == effective_before
    assert manager.is_ready(FOLLOWER, SYMBOL)
    assert manager.confirmed(FOLLOWER, SYMBOL) == effective_before
    assert await _follower_leverage(client) == effective_before
    both = await asyncio.gather(
        manager.prepare_symbol(FOLLOWER, SYMBOL), manager.prepare_symbol(FOLLOWER, SYMBOL)
    )
    assert list(both) == [effective_before, effective_before]


async def test_unready_control_plane_skips_entry_then_worker_provisions(lev_stack):
    client, manager = lev_stack["client"], lev_stack["manager"]
    coordinator, projector = lev_stack["coordinator"], lev_stack["projector"]

    await _master_open_long(client, projector, QTY)
    await projector.rebuild_full(client, "main")

    actual = await coordinator.snapshot_follower(lev_stack["fr"])
    _, skips = await coordinator.targets_for(FOLLOWER, projector.state, actual, lev_stack["policy"])
    assert any(s.reason is SkipReason.LEVERAGE_NOT_READY for s in skips), [s.reason for s in skips]

    await _drive(lev_stack)
    assert await symbol_qty(client, FOLLOWER) == 0
    assert await client.open_orders(FOLLOWER, symbol=SYMBOL) == []
    assert manager.pending_count() >= 1 and not manager.is_ready(FOLLOWER, SYMBOL)

    stop_event = asyncio.Event()
    worker = asyncio.create_task(manager.run(stop_event))
    try:

        async def ready() -> bool:
            return manager.is_ready(FOLLOWER, SYMBOL)

        await wait_for(ready, 25, "worker provisioning", interval=0.4)
    finally:
        stop_event.set()
        with contextlib.suppress(asyncio.CancelledError, TimeoutError):
            await asyncio.wait_for(worker, timeout=10)
    assert manager.is_ready(FOLLOWER, SYMBOL), "worker failed to provision against real API"

    await _drive(lev_stack)
    await _wait_open(client, 30, "entry visibility")
    await _wait_cond_count(client, 1, 20, "protective stop placement")


async def test_rejected_set_blocks_dependents_but_close_executes(lev_stack):
    client, executor, manager = lev_stack["client"], lev_stack["executor"], lev_stack["manager"]
    await manager.refresh_catalog()
    await manager.prepare_account(FOLLOWER, [SYMBOL])
    valid_leverage = manager.confirmed(FOLLOWER, SYMBOL)
    assert valid_leverage is not None and valid_leverage > 0

    await place(
        client,
        FOLLOWER,
        PlaceOrderRequest(
            SYMBOL,
            Side.BUY,
            "MARKET",
            D("0.001"),
            position_side=PosSide.BOTH,
            new_order_resp_type="RESULT",
            new_client_order_id=f"lev-base-{int(time.time() * 1000)}"[:36],
        ),
    )
    baseline = await _wait_open(client, 20, "baseline position visibility")

    stamp = int(time.time() * 1000)
    failing_plan = _lev_plan("999", ActionKind.MARKET_OPEN, Side.BUY, QTY, f"lev-dep-open-{stamp}")
    results = await executor.submit(failing_plan, client=client)
    assert {"FAILED", "BLOCKED"} <= {r.status for r in results}, results

    await asyncio.sleep(4)
    assert await symbol_qty(client, FOLLOWER) == baseline, "dependent entry must not execute"

    closing_plan = _lev_plan(
        "999",
        ActionKind.MARKET_CLOSE,
        Side.SELL,
        baseline,
        f"lev-free-close-{stamp}",
        depends=False,
    )
    close_results = await executor.submit(closing_plan, client=client)
    assert {"FAILED", "CONFIRMED"} <= {r.status for r in close_results}, close_results
    await wait_flat(client, FOLLOWER, timeout_s=20, interval_s=0.5)

    await client.set_leverage(FOLLOWER, SYMBOL, valid_leverage)
    healed_plan = _lev_plan(
        str(valid_leverage),
        ActionKind.MARKET_OPEN,
        Side.BUY,
        QTY,
        f"lev-heal-open-{stamp}",
        action_id="leverage:BTCUSDT-heal",
    )
    healed = await executor.submit(healed_plan, client=client)
    assert all(r.status in {"CONFIRMED", "SUBMITTED"} for r in healed), healed
    await _wait_open(client, 20, "healed entry visibility")


async def test_real_downshift_stays_ready_without_worker_upshift(lev_stack):
    client, manager, projector = lev_stack["client"], lev_stack["manager"], lev_stack["projector"]
    await manager.refresh_catalog()
    await manager.prepare_account(FOLLOWER, [SYMBOL])
    initial_leverage = manager.confirmed(FOLLOWER, SYMBOL)
    assert initial_leverage is not None and initial_leverage > 1
    await _master_open_long(client, projector, QTY)
    await _drive(lev_stack)
    assert await _wait_open(client, 30, "initial entry visibility") > 0

    downshift = max(1, min(20, initial_leverage - 1))
    await client.set_leverage(FOLLOWER, SYMBOL, downshift)

    await flatten(client, "main", False, "lev-mc", symbol=SYMBOL)
    await _drive(lev_stack)
    await wait_flat(client, FOLLOWER, timeout_s=30, interval_s=0.5)
    assert manager.is_ready(FOLLOWER, SYMBOL) and manager.confirmed(FOLLOWER, SYMBOL) == downshift

    await _master_open_long(client, projector, QTY * 2)
    await _drive(lev_stack)
    assert abs(await _wait_open(client, 40, "entry at downshifted leverage")) >= D("0.001")
    assert await _wait_cond_count(client, 1, 20, "protection at downshifted leverage") == 1
    assert await _follower_leverage(client) == downshift

    report = await manager.prepare_account(FOLLOWER, [SYMBOL])
    assert report.failed == {}, report.failed
    assert report.confirmed[SYMBOL] == downshift
    assert await _follower_leverage(client) == downshift and manager.is_ready(FOLLOWER, SYMBOL)
