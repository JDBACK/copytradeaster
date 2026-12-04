"""Signed testnet scenarios covering docs/ENGINE_TEST_STATUS_2026-08.md acceptance gates."""

from __future__ import annotations

import asyncio
import contextlib
import json
import os
import signal
import sys
import time
from decimal import Decimal as D
from pathlib import Path

import httpx
import pytest

from copytradeaster.app import App
from copytradeaster.aster.rate_limits import RateLimits
from copytradeaster.aster.trading_api import AsterClient, AsterError, PlaceOrderRequest
from copytradeaster.cli.main import _emergency_close_all, _set_pause
from copytradeaster.config import Settings
from copytradeaster.credentials.service import SqliteCredentials
from copytradeaster.domain.models import ActionKind, ExecutionAction, ExecutionPlan, PosSide, Side
from copytradeaster.storage.database import Database
from copytradeaster.storage.repositories import CommandRepo, NonceStore, OrderLinkRepo, SettingsRepo
from copytradeaster.trading.executor import Executor, resolve_boot_unknowns

try:
    from tests.testnet.support.live_acceptance import leg_qtys
    from tests.testnet.support.live_matrix import (
        assert_flat,
        close_master_long,
        flatten_account,
        follower_stops,
        open_master_long,
        position_side,
        ready_flag,
        wait_for,
    )
except ModuleNotFoundError:
    sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
    from tests.testnet.support.live_acceptance import leg_qtys
    from tests.testnet.support.live_matrix import (
        assert_flat,
        close_master_long,
        flatten_account,
        follower_stops,
        open_master_long,
        position_side,
        ready_flag,
        wait_for,
    )

pytestmark = pytest.mark.testnet

SYMBOL, QTY, QTY_RED = "BTCUSDT", D("0.002"), D("0.001")


class _Trader:
    def __init__(self, client: AsterClient, aid: str, pside: PosSide, ro: bool):
        self.client, self.aid, self.pside, self.ro = client, aid, pside, ro

    async def mkt(self, side: Side, qty: D, coid: str, ro: bool = False):
        req = PlaceOrderRequest(
            SYMBOL,
            side,
            "MARKET",
            qty,
            reduce_only=ro,
            position_side=self.pside,
            new_client_order_id=coid[:36],
            new_order_resp_type="RESULT",
        )
        return await self.client.place_order(self.aid, req)

    async def cond(
        self, qty: D | None, price: D, coid: str, kind: str = "STOP_MARKET", cp: bool = False
    ):
        req = PlaceOrderRequest(
            SYMBOL,
            Side.SELL,
            kind,
            qty,
            stop_price=price,
            reduce_only=False if cp else self.ro,
            close_position=cp,
            position_side=self.pside,
            working_type="MARK_PRICE",
            new_client_order_id=coid[:36],
        )
        return await self.client.place_order(self.aid, req)


def _make_client(
    http: httpx.AsyncClient, settings: Settings, creds: SqliteCredentials, db: Database
) -> AsterClient:
    limiter = RateLimits(
        settings.weight_limit_per_min, settings.orders_limit_per_min, settings.orders_limit_per_10s
    )
    return AsterClient(http, settings.rest_base_url, limiter, creds, creds, NonceStore(db))


def _main_id(creds: SqliteCredentials) -> str:
    ids = creds.account_ids()
    return "main" if "main" in ids else ids[0]


def _action(
    kind: ActionKind,
    payload: dict,
    coid: str | None = None,
    *,
    replaces: str | None = None,
    priority: int = 1,
    revision: int = 0,
    depends_on: str | None = None,
) -> ExecutionAction:
    return ExecutionAction(
        kind,
        SYMBOL,
        payload,
        coid,
        replaces,
        priority,
        revision=revision,
        depends_on_client_order_id=depends_on,
    )


async def _submit(executor: Executor, *actions: ExecutionAction):
    return await executor.submit(ExecutionPlan("main", None, list(actions)))


def _market_open_payload(hedge: bool) -> dict:
    extra = {"positionSide": PosSide.LONG.value} if hedge else {}
    return {
        "symbol": SYMBOL,
        "side": "BUY",
        "type": "MARKET",
        "quantity": format(QTY, "f"),
        "newOrderRespType": "RESULT",
        **extra,
    }


def _journal_executor(client_obj, db: Database, *, with_settings: bool = False) -> Executor:
    kw = {"settings": SettingsRepo(db)} if with_settings else {}
    return Executor(lambda _aid: client_obj, CommandRepo(db), OrderLinkRepo(db), {}, **kw)


def _close_action(coid: str, qty: D, revision: int = 0, hedge: bool = False) -> ExecutionAction:
    payload = {
        "symbol": SYMBOL,
        "side": "SELL",
        "type": "MARKET",
        "quantity": str(qty),
        "newOrderRespType": "RESULT",
        **({"positionSide": "LONG"} if hedge else {"reduceOnly": "true"}),
    }
    return _action(ActionKind.MARKET_CLOSE, payload, coid, revision=revision)


async def _open_long(client: AsterClient, qty: D, hedge: bool) -> None:
    t = _Trader(client, "main", PosSide.LONG if hedge else PosSide.BOTH, not hedge)
    await t.mkt(Side.BUY, qty, f"tn-open-{time.time_ns()}")


def _prot_payload(hedge: bool, stop_price: str, order_type: str, qty: str = "0.002") -> dict:
    return {
        "symbol": SYMBOL,
        "side": "SELL",
        "type": order_type,
        "quantity": qty,
        "stopPrice": stop_price,
        **({"positionSide": "LONG"} if hedge else {"reduceOnly": "true"}),
    }


async def _open_pos(client: AsterClient, aid: str = "main"):
    return next(p for p in await client.position_risk(aid, SYMBOL) if p.position_amt != 0)


async def _btc_position(client: AsterClient) -> D:
    for p in await client.position_risk("main", SYMBOL):
        if p.position_side.value in ("BOTH", "LONG"):
            return p.position_amt
    return D(0)


@pytest.fixture(scope="module")
def settings(tmp_path_factory) -> Settings:
    return Settings(log_path=tmp_path_factory.mktemp("signed-logs") / "copytradeaster.log")


@pytest.fixture
async def db(settings):
    async with Database(settings.db_path) as database:
        await database.migrate()
        yield database


@pytest.fixture
async def creds(settings, db):
    c = SqliteCredentials(db, settings.encryption_key_bytes())
    await c.load()
    if not c.account_ids():
        pytest.skip("no accounts imported - run import-wallet first")
    return c


@pytest.fixture
async def clients(settings, creds, db):
    if "testnet" not in settings.rest_base_url.lower():
        pytest.fail(f"signed tests are restricted to testnet, got {settings.rest_base_url!r}")
    async with httpx.AsyncClient(timeout=httpx.Timeout(15.0)) as http:
        yield {"main": _make_client(http, settings, creds, db)}


async def test_server_time_drift(clients):
    assert abs(await clients["main"].server_time() - int(time.time() * 1000)) < 5000


async def test_account_reads_both_roles(clients, creds):
    for aid in creds.account_ids():
        assert any(b.asset == "USDT" for b in await clients["main"].balance(aid))
        assert isinstance(await clients["main"].position_risk(aid), list)
        assert isinstance(await clients["main"].open_orders(aid), list)


async def test_follower_agent_permissions_signed_v3(clients, creds, settings):
    follower_ids = creds.account_ids("follower")
    if not follower_ids:
        pytest.skip("no follower credentials imported")
    client = clients["main"]
    for aid in follower_ids:
        agent, identity = await client.agent(aid), creds.identity(aid)
        assert agent.agent_address is not None
        assert agent.agent_address.casefold() == identity.signer.casefold()
        assert agent.can_read and agent.can_perp_trade and agent.can_withdraw is False
        assert agent.expired is not None and agent.expired > int(time.time() * 1000)
        if settings.require_agent_ip_whitelist and not settings.testnet_ip_whitelist_override:
            assert agent.ip_whitelist


async def test_listen_key_lifecycle(clients, creds):
    main_id = _main_id(creds)
    assert await clients["main"].start_listen_key(main_id)
    await clients["main"].keepalive_listen_key(main_id)
    await clients["main"].close_listen_key(main_id)


async def test_master_market_open_partial_close_and_stop_replace(clients, creds):
    client, main_id = clients["main"], _main_id(creds)
    hedge = await client.get_position_mode(main_id)
    t = _Trader(client, main_id, PosSide.LONG if hedge else PosSide.BOTH, not hedge)
    filters = (await client.exchange_info(force=True)).tradable_filters()[SYMBOL]
    rows = await client.position_risk(main_id, SYMBOL)
    mark, ts = (D(str(rows[0].mark_price)) if rows else D("65000")), int(time.time())

    assert (await t.mkt(Side.BUY, QTY, f"tn-open-{ts}")).status in ("FILLED", "NEW")
    stop = await t.cond(QTY, (mark - D("500")).quantize(filters.tick_size), f"tn-sl-{ts}")
    await client.cancel_order(main_id, SYMBOL, orig_client_order_id=stop.client_order_id)
    new_stop = (mark - D("600")).quantize(filters.tick_size)
    assert (await t.cond(QTY, new_stop, f"tn-sl2-{ts}")).stop_price == new_stop

    tp_sp = (mark + D("800")).quantize(filters.tick_size)
    tp = await t.cond(QTY, tp_sp, f"tn-tp-{ts}", "TAKE_PROFIT_MARKET")
    assert tp.status in ("NEW", "FILLED")

    partial_qty = (QTY * D("0.25")).quantize(filters.step_size)
    if partial_qty >= filters.min_qty:
        await t.mkt(Side.SELL, partial_qty, f"tn-pc-{ts}", ro=t.ro)

    for o in await client.open_orders(main_id, symbol=SYMBOL):
        await client.cancel_order(main_id, SYMBOL, orig_client_order_id=o.client_order_id)
        await asyncio.sleep(0.05)
    pos_list = await client.position_risk(main_id, SYMBOL)
    remaining = abs(pos_list[0].position_amt) if pos_list else D(0)
    if remaining > 0:
        await t.mkt(Side.SELL, remaining, f"tn-flat-{ts}", ro=t.ro)


async def test_insufficient_margin_fails_cleanly(clients, creds):
    client, main_id = clients["main"], _main_id(creds)
    pside = await position_side(client, main_id)
    t = _Trader(client, main_id, pside, pside == PosSide.BOTH)
    with pytest.raises(AsterError) as exc_info:
        await t.mkt(Side.BUY, D("5"), f"tn-big-{int(time.time())}")
    assert exc_info.value.code in (-2018, -2019, -4014, -4131)


async def _run_pm_b1_sigkill_worker(journal_path: str) -> None:
    worker_settings = Settings()
    if "testnet" not in worker_settings.rest_base_url.lower():
        raise RuntimeError("PM-B1 SIGKILL worker is restricted to testnet")
    source_db = Database(worker_settings.db_path)
    await source_db.connect()
    worker_creds = SqliteCredentials(source_db, worker_settings.encryption_key_bytes())
    await worker_creds.load()
    if "main" not in worker_creds.account_ids():
        raise RuntimeError("main credentials are required")
    real = _make_client(
        httpx.AsyncClient(timeout=httpx.Timeout(15.0)), worker_settings, worker_creds, source_db
    )
    journal = Database(Path(journal_path))
    await journal.connect()
    await journal.migrate()
    hedge = await real.get_position_mode("main")

    class KillAfterAcceptedClient:
        async def position_risk(self, account_id, symbol=None):
            return await real.position_risk(account_id, symbol)

        async def place_order(self, account_id, req):
            await real.place_order(account_id, req)
            os.kill(os.getpid(), signal.SIGKILL)
            raise AssertionError("SIGKILL returned")

    executor = _journal_executor(KillAfterAcceptedClient(), journal, with_settings=True)
    action = _action(ActionKind.MARKET_OPEN, _market_open_payload(hedge), "pm-b1-sigkill")
    await _submit(executor, action)
    raise AssertionError("worker survived accepted MARKET")


async def test_market_response_lost_recovers_from_real_all_orders_once(clients, creds, tmp_path):
    if "main" not in creds.account_ids():
        pytest.skip("main credentials are required for signed UNKNOWN recovery")
    real = clients["main"]
    await flatten_account(real, "main")
    hedge = bool(await real.get_position_mode("main"))
    journal = Database(tmp_path / "unknown-recovery.sqlite3")
    await journal.connect()
    await journal.migrate()

    class LostResponseClient:
        def __init__(self):
            self.place_calls, self.accepted_coid = 0, ""

        async def position_risk(self, account_id, symbol=None):
            return await real.position_risk(account_id, symbol)

        async def place_order(self, account_id, req):
            self.place_calls += 1
            accepted = await real.place_order(account_id, req)
            self.accepted_coid = accepted.client_order_id
            raise AsterError(-1000, "injected lost response", http_status=503)

        async def query_order(self, account_id, symbol, **kwargs):
            return None

        async def query_order_history(self, account_id, symbol, *, orig_client_order_id):
            return await real.query_order_history(
                account_id, symbol, orig_client_order_id=orig_client_order_id
            )

    wrapped = LostResponseClient()
    executor = _journal_executor(wrapped, journal, with_settings=True)
    try:
        action = _action(ActionKind.MARKET_OPEN, _market_open_payload(hedge), "pm-b1-live")
        result = await _submit(executor, action)
        assert result[0].status == "CONFIRMED" and wrapped.place_calls == 1
        row = await CommandRepo(journal).get(result[0].command_key)
        assert row is not None and row["client_order_id"] == wrapped.accepted_coid
        assert "history:FILLED" in str(row["last_error"])
        history = await real.query_order_history(
            "main", SYMBOL, orig_client_order_id=wrapped.accepted_coid
        )
        assert history is not None and history.executed_qty == QTY
    finally:
        await flatten_account(real, "main")
        await assert_flat(real, ["main"])
        await journal.close()


def _sub_env() -> dict[str, str]:
    root = str(Path(__file__).resolve().parents[2])
    prev = os.environ.get("PYTHONPATH", "")
    return {**os.environ, "PYTHONPATH": f"{root}{os.pathsep}{prev}" if prev else root}


async def test_market_sigkill_sending_recovers_without_second_order(clients, creds, tmp_path):
    if "main" not in creds.account_ids():
        pytest.skip("main credentials are required for signed SIGKILL recovery")
    real = clients["main"]
    await flatten_account(real, "main")
    journal_path = tmp_path / "unknown-sigkill.sqlite3"
    try:
        proc = await asyncio.create_subprocess_exec(
            sys.executable,
            __file__,
            "--pm-b1-sigkill-worker",
            str(journal_path),
            env=_sub_env(),
            stdout=asyncio.subprocess.DEVNULL,
            stderr=asyncio.subprocess.DEVNULL,
        )
        try:
            await asyncio.wait_for(proc.wait(), timeout=45)
        except TimeoutError:
            proc.kill()
            await proc.wait()
            pytest.fail("PM-B1 SIGKILL worker timed out")
        assert proc.returncode == -signal.SIGKILL

        async with Database(journal_path) as journal:
            commands = CommandRepo(journal)
            in_flight = await commands.in_flight()
            assert len(in_flight) == 1
            row = in_flight[0]
            assert row["status"] == "SENDING" and row["recovery_context"]
            coid = str(row["client_order_id"])

            hist_before = await real.query_order_history("main", SYMBOL, orig_client_order_id=coid)
            assert hist_before is not None and hist_before.executed_qty == QTY
            report = await resolve_boot_unknowns(lambda _a: real, commands, OrderLinkRepo(journal))
            assert report.confirmed == 1 and report.unresolved == 0
            recovered = await commands.get(str(row["command_key"]))
            assert recovered is not None and recovered["status"] == "CONFIRMED"
            hist_after = await real.query_order_history("main", SYMBOL, orig_client_order_id=coid)
            assert hist_after is not None and hist_after.order_id == hist_before.order_id
            assert sum(abs(p.position_amt) for p in await real.position_risk("main", SYMBOL)) == QTY
    finally:
        await flatten_account(real, "main")
        await assert_flat(real, ["main"])


async def test_close_position_contract_one_way_and_hedge(clients):
    client = clients["main"]
    original_hedge = bool(await client.get_position_mode("main"))
    try:
        for hedge in (False, True):
            await flatten_account(client, "main")
            if bool(await client.get_position_mode("main")) != hedge:
                await client.set_position_mode("main", hedge)
            pside, stamp = (PosSide.LONG if hedge else PosSide.BOTH), int(time.time() * 1000)
            t = _Trader(client, "main", pside, not hedge)
            await t.mkt(Side.BUY, QTY, f"cp-open-{int(hedge)}-{stamp}")
            pos = await _open_pos(client)
            tick = (await client.exchange_info()).tradable_filters()[SYMBOL].tick_size
            for kind, level in (
                ("STOP_MARKET", pos.entry_price - D("1500")),
                ("TAKE_PROFIT_MARKET", pos.entry_price + D("1500")),
            ):
                trigger = (level / tick).to_integral_value() * tick
                coid = f"cp-{kind[:2].lower()}-{int(hedge)}-{stamp}"
                placed = await t.cond(None, trigger, coid, kind, cp=True)
                q = await client.query_order(
                    "main", SYMBOL, orig_client_order_id=placed.client_order_id
                )
                assert q is not None and q.close_position and q.orig_qty == 0
                assert q.position_side == pside and q.reduce_only is True
                await client.cancel_order(
                    "main", SYMBOL, orig_client_order_id=placed.client_order_id
                )
        await flatten_account(client, "main")
    finally:
        await flatten_account(client, "main")
        if bool(await client.get_position_mode("main")) != original_hedge:
            await client.set_position_mode("main", original_hedge)


async def test_emergency_close_all_twice_uses_distinct_real_generations(clients, creds, db):
    if "copyc1" not in creds.account_ids():
        pytest.skip("copyc1 is required for emergency signed proof")
    client, started = clients["main"], time.time()
    try:
        await flatten_account(client, "copyc1")
        for _ in range(2):
            await _set_pause(False)
            pside = await position_side(client, "copyc1")
            t = _Trader(client, "copyc1", pside, pside == PosSide.BOTH)
            await t.mkt(Side.BUY, QTY, f"emg-open-{time.time_ns()}")
            assert await _emergency_close_all() == 0
            assert all(p.position_amt == 0 for p in await client.position_risk("copyc1", SYMBOL))

        rows = await db.fetchall(
            "SELECT operation_id, status FROM execution_commands"
            " WHERE account_id='copyc1' AND kind='MARKET_CLOSE'"
            " AND operation_id IS NOT NULL AND created_at>=?",
            (time.strftime("%Y-%m-%dT%H:%M:%S", time.gmtime(started)),),
        )
        operation_ids = {str(row["operation_id"]) for row in rows}
        assert len(operation_ids) == 2, operation_ids
        assert all(str(row["status"]) == "CONFIRMED" for row in rows)
        srepo = SettingsRepo(db)
        assert await srepo.get_flag("allow_new_entries") == "false"
        assert await srepo.get_flag("emergency_active") == "true"
    finally:
        await flatten_account(client, "copyc1")


async def test_boot_recovery_real_found_and_not_found(clients, db, creds):
    aid = "copyc3"
    if aid not in creds.account_ids():
        pytest.skip(f"{aid} credentials are required for signed boot recovery")
    client = clients["main"]
    await flatten_account(client, aid)
    hedge = bool(await client.get_position_mode(aid))
    t = _Trader(client, aid, PosSide.LONG if hedge else PosSide.BOTH, not hedge)
    stamp = time.time_ns()
    try:
        await t.mkt(Side.BUY, QTY, f"boot-open-{stamp}")
        level = ((await _open_pos(client, aid)).entry_price - D("1800")).quantize(D("0.1"))
        found_coid = f"boot-found-{stamp}"[:36]
        await t.cond(QTY, level, found_coid)
        commands = CommandRepo(db)
        found_key, missing_key = f"boot-found-key-{stamp}", f"boot-missing-key-{stamp}"
        for key, coid, status in (
            (found_key, found_coid, "SENDING"),
            (missing_key, f"boot-missing-{stamp}"[:36], "UNKNOWN"),
        ):
            await commands.insert(
                key, aid, None, "PLACE_STOP", json.dumps({"symbol": SYMBOL}), 1, coid
            )
            await commands.set_status(key, status)

        before = len(await client.open_orders(aid, SYMBOL))
        report = await resolve_boot_unknowns(lambda _aid: client, commands, OrderLinkRepo(db))
        after = len(await client.open_orders(aid, SYMBOL))
        assert report.confirmed >= 1 and report.failed_not_found >= 1
        assert (await commands.get(found_key))["status"] == "CONFIRMED"
        assert (await commands.get(missing_key))["status"] == "FAILED"
        assert before == after
    finally:
        await flatten_account(client, aid)


async def test_real_app_ws_ready_reconnect_and_cleanup(clients, creds, settings):
    real_followers = [aid for aid in ("copyc1", "copyc2", "copyc3") if aid in creds.account_ids()]
    if not real_followers:
        pytest.skip("at least one imported follower is required")
    client = clients["main"]
    await _emergency_close_all()
    await _set_pause(False)
    await flatten_account(client, "main")
    app, started = App(settings), False

    async def snapshot_followers() -> dict[str, tuple[D, int]]:
        return {
            aid: (
                sum(
                    (abs(v) for v in leg_qtys(await client.position_risk(aid, SYMBOL)).values()),
                    D(0),
                ),
                len(await follower_stops(client, aid, symbol=SYMBOL)),
            )
            for aid in real_followers
        }

    try:
        await app.start()
        started = True
        assert app._ready and app._stream_connect_count >= 1 and await ready_flag(app)
        pside = await position_side(client, "main")
        opened = await open_master_long(client, pside, "app")

        async def followers_protected() -> bool:
            return all(q > 0 and s == 1 for q, s in (await snapshot_followers()).values())

        await wait_for(followers_protected, 60, "followers protected from real WS event")
        before = await snapshot_followers()

        await app.master_client.close_listen_key("main")

        async def reconnected() -> bool:
            return app._stream_reconnect_count >= 1

        await wait_for(reconnected, 60, "master user stream reconnect")
        await asyncio.sleep(2)
        assert await snapshot_followers() == before

        await client.cancel_order("main", SYMBOL, orig_client_order_id=opened["stop_coid"])
        await close_master_long(client, pside, "app")
        await app._on_master_critical("signed-synthetic-autoclose")

        async def everybody_flat() -> bool:
            return all(
                [
                    not any(leg_qtys(await client.position_risk(aid, SYMBOL)).values())
                    for aid in ["main", *real_followers]
                ]
            )

        await wait_for(everybody_flat, 60, "App-driven follower cleanup")
    finally:
        with contextlib.suppress(Exception):
            await flatten_account(client, "main")
        if started:
            with contextlib.suppress(Exception):
                await app.stop()
        else:
            with contextlib.suppress(Exception):
                await app.http.aclose()
            with contextlib.suppress(Exception):
                await app.db.close()
        with contextlib.suppress(Exception):
            await _emergency_close_all()

    async with Database(settings.db_path) as audit:
        assert await SettingsRepo(audit).get_flag("ready") == "false"


async def test_double_identical_close_sends_both_commands(clients, db):
    client, executor = clients["main"], _journal_executor(clients["main"], db)
    await flatten_account(client, "main")
    hedge = bool(await client.get_position_mode("main"))
    await _open_long(client, D("0.003"), hedge)
    assert await _btc_position(client) >= D("0.003")

    ts, base_rev = int(time.time() * 1000), int(time.time()) % 1_000_000_000
    r1 = await _submit(executor, _close_action(f"tn-c1a-{ts}", QTY_RED, base_rev, hedge))
    assert all(r.status == "CONFIRMED" for r in r1), r1
    mid = await _btc_position(client)
    assert mid <= D("0.002"), mid

    r2 = await _submit(executor, _close_action(f"tn-c1b-{ts}", QTY_RED, base_rev + 1, hedge))
    assert all(r.status == "CONFIRMED" for r in r2), r2
    assert await _btc_position(client) <= mid - QTY_RED + D("0.0000001")


async def test_one_tick_stop_replace_reaches_exchange(clients, db):
    client, executor = clients["main"], _journal_executor(clients["main"], db)
    await flatten_account(client, "main")
    hedge = bool(await client.get_position_mode("main"))
    await _open_long(client, QTY, hedge)
    pos, tick, ts = await _open_pos(client), D("0.1"), int(time.time() * 1000)
    base_sp = ((pos.entry_price - D("1500")) / tick).to_integral_value() * tick
    place = _action(
        ActionKind.PLACE_STOP, _prot_payload(hedge, str(base_sp), "STOP_MARKET"), f"tn-st-a-{ts}"
    )
    res = await _submit(executor, place)
    assert res[0].status == "CONFIRMED", res
    resting = {o.stop_price: o for o in await client.open_orders("main", SYMBOL)}
    assert base_sp in resting
    old_coid, moved = resting[base_sp].client_order_id, base_sp + tick

    place2 = _action(
        ActionKind.PLACE_STOP,
        _prot_payload(hedge, str(moved), "STOP_MARKET"),
        f"tn-st-b-{ts}",
        replaces=old_coid,
        priority=2,
        revision=1,
    )
    cancel_old = _action(
        ActionKind.CANCEL_ORDER,
        {"symbol": SYMBOL, "origClientOrderId": old_coid},
        replaces=old_coid,
        priority=2,
        revision=1,
        depends_on=place2.client_order_id,
    )
    res2 = await _submit(executor, place2, cancel_old)
    assert all(r.status == "CONFIRMED" for r in res2), res2
    levels = {o.stop_price for o in await client.open_orders("main", SYMBOL)}
    assert moved in levels and base_sp not in levels
    await flatten_account(client, "main")


async def test_tp_removal_cancels_resting_take_profit(clients, db):
    client, executor = clients["main"], _journal_executor(clients["main"], db)
    await flatten_account(client, "main")
    hedge = bool(await client.get_position_mode("main"))
    await _open_long(client, QTY, hedge)
    pos, ts = await _open_pos(client), int(time.time() * 1000)
    tp_level = ((pos.entry_price + D("2000")) / D("0.1")).to_integral_value() * D("0.1")
    place = _action(
        ActionKind.PLACE_TP,
        _prot_payload(hedge, str(tp_level), "TAKE_PROFIT_MARKET"),
        f"tn-tp-a-{ts}",
    )
    assert (await _submit(executor, place))[0].status == "CONFIRMED"
    tps = [o for o in await client.open_orders("main", SYMBOL) if o.type.startswith("TAKE_PROFIT")]
    assert tps, "resting TP expected"
    coid = tps[0].client_order_id
    cancel = _action(
        ActionKind.CANCEL_ORDER,
        {"symbol": SYMBOL, "origClientOrderId": coid},
        replaces=coid,
        revision=1,
    )
    assert (await _submit(executor, cancel))[0].status == "CONFIRMED"
    assert [
        o for o in await client.open_orders("main", SYMBOL) if o.type.startswith("TAKE_PROFIT")
    ] == []
    await flatten_account(client, "main")


async def test_one_way_signed_cycle(clients, creds):
    client, main_id = clients["main"], _main_id(creds)
    original_hedge = await client.get_position_mode(main_id)
    await flatten_account(client, main_id)
    if original_hedge:
        await client.set_position_mode(main_id, False)

    ts, t = int(time.time() * 1000), _Trader(client, main_id, PosSide.BOTH, True)
    try:
        tick = (await client.exchange_info(force=True)).tradable_filters()[SYMBOL].tick_size
        assert (await t.mkt(Side.BUY, QTY, f"tn-ow-open-{ts}")).status in ("FILLED", "NEW")
        pos = await _open_pos(client, main_id)
        assert pos.position_side == PosSide.BOTH and abs(pos.position_amt) >= QTY

        first_sp = ((pos.entry_price - D("500")) / tick).to_integral_value() * tick
        first_stop = await t.cond(QTY, first_sp, f"tn-ow-sl-a-{ts}")
        assert first_stop.status in ("NEW", "FILLED")
        await client.cancel_order(main_id, SYMBOL, orig_client_order_id=first_stop.client_order_id)

        second_sp = first_sp - tick
        assert (await t.cond(QTY, second_sp, f"tn-ow-sl-b-{ts}")).stop_price == second_sp

        await t.mkt(Side.SELL, QTY_RED, f"tn-ow-partial-{ts}", ro=True)
        remaining = sum(
            (abs(v) for v in leg_qtys(await client.position_risk(main_id, SYMBOL)).values()), D(0)
        )
        assert remaining < QTY

        tp = await t.cond(
            remaining, pos.entry_price + D("800"), f"tn-ow-tp-{ts}", "TAKE_PROFIT_MARKET"
        )
        assert tp.status in ("NEW", "FILLED")

        for order in await client.open_orders(main_id, symbol=SYMBOL):
            await client.cancel_order(main_id, SYMBOL, orig_client_order_id=order.client_order_id)
        if remaining > 0:
            await t.mkt(Side.SELL, remaining, f"tn-ow-flat-{ts}", ro=True)
        await assert_flat(client, [main_id])
    finally:
        await flatten_account(client, main_id)
        if original_hedge:
            await client.set_position_mode(main_id, True)


if __name__ == "__main__":
    if len(sys.argv) != 3 or sys.argv[1] != "--pm-b1-sigkill-worker":
        raise SystemExit("test module is executable only as the PM-B1 SIGKILL worker")
    try:
        asyncio.run(_run_pm_b1_sigkill_worker(sys.argv[2]))
    except BaseException:
        os._exit(70)
