"""Signed §10.9 history lifecycle, money, HTTP, restart, and SL fill acceptance on testnet."""

from __future__ import annotations

import asyncio
import contextlib
import time
from datetime import UTC, datetime
from decimal import ROUND_DOWN
from decimal import Decimal as D
from pathlib import Path
from typing import Any

import httpx
import pytest
from aiohttp.test_utils import TestClient, TestServer

from copytradeaster.application.models import TradeUnavailableError
from copytradeaster.application.service import UserApplicationService
from copytradeaster.aster.rate_limits import RateLimits
from copytradeaster.aster.trading_api import AsterClient, AsterError
from copytradeaster.config import Settings
from copytradeaster.credentials.service import SqliteCredentials
from copytradeaster.domain.models import (
    ActionKind,
    ExecutionAction,
    ExecutionPlan,
    PosSide,
    RiskPolicy,
    Side,
)
from copytradeaster.history.accounting import AccountingProof, account_episode
from copytradeaster.history.capture import HistoryCapture
from copytradeaster.history.projection import HistoryProjection
from copytradeaster.history.reader import HistoryReader, Window
from copytradeaster.history.sync import HistorySynchronizer
from copytradeaster.miniapp.server import create_miniapp_app
from copytradeaster.notifications.delivery import recover_user_events_durable
from copytradeaster.notifications.router import NotificationRouter
from copytradeaster.storage.database import Database
from copytradeaster.storage.episodes import EpisodeRepository
from copytradeaster.storage.events import EventRepository
from copytradeaster.storage.history import HistoryRepository, HistoryScope
from copytradeaster.storage.repositories import (
    AccountRepo,
    CommandRepo,
    NonceStore,
    OrderLinkRepo,
    SettingsRepo,
    TelegramUserRepo,
)
from copytradeaster.trading.executor import Executor
from tests.conftest import auth_headers
from tests.testnet.support.live_acceptance import leg_qtys, wait_flat, wait_qty

pytestmark = pytest.mark.testnet

ACCOUNT, SYMBOL, QTY = "copyc2", "BTCUSDT", D("0.001")
USER_ID, POLL_TIMEOUT_S, HTTP_TOKEN = 7001, 90.0, "123456:TEST-TOKEN"
_FILLS_SINCE = "SELECT * FROM follower_fills WHERE account_id=? AND symbol=? AND executed_at>=?"


class _LiveRuntime:
    def __init__(self, db: Database):
        self.db, self.testnet = db, True
        self.snapshot: dict | None = {"positions": {}, "available_usdt": "10000"}
        self.snapshot_at = datetime.now(UTC)

    async def cached_snapshot(self, account_id: str):
        return (self.snapshot, self.snapshot_at) if self.snapshot else None

    async def refresh_snapshot(self, account_id: str):
        return await self.cached_snapshot(account_id)

    async def account_version(self, account_id: str) -> str:
        return "live"

    async def symbol_assets(self, account_id: str, symbols: list[str]):
        return {s: "BTC" if s == "BTCUSDT" else None for s in symbols}


class _RecordingClient:
    def __init__(self, inner: AsterClient):
        self._inner = inner
        self.order_ids: list[int] = []
        self.fail_post_send_once = False

    def __getattr__(self, name: str):
        return getattr(self._inner, name)

    async def place_order(self, account_id: str, req):
        order = await self._inner.place_order(account_id, req)
        self.order_ids.append(int(order.order_id))
        if self.fail_post_send_once:
            self.fail_post_send_once = False
            raise TimeoutError("injected post-send transport loss")
        return order


def _close_mode_extras(*, hedge: bool, leg: str | None = None) -> dict:
    return ({"positionSide": leg} if leg else {}) if hedge else {"reduceOnly": "true"}


def _plan(op_id: str, action: ExecutionAction) -> ExecutionPlan:
    return ExecutionPlan(ACCOUNT, None, [action], operation_id=op_id)


def _market_action(
    kind: ActionKind, side: Side, qty: D, coid: str, pside: PosSide
) -> ExecutionAction:
    payload = {
        "symbol": SYMBOL,
        "side": side.value,
        "type": "MARKET",
        "quantity": format(qty, "f"),
        "positionSide": pside.value,
        "newOrderRespType": "RESULT",
    }
    return ExecutionAction(kind, SYMBOL, payload, coid, None, 1)


def _cancel_action(coid: str, exchange_coid: str) -> ExecutionAction:
    payload = {"symbol": SYMBOL, "origClientOrderId": exchange_coid}
    return ExecutionAction(ActionKind.CANCEL_ORDER, SYMBOL, payload, coid, exchange_coid, 1)


def _build_history(db: Database, client: AsterClient):
    history, episodes = HistoryRepository(db), EpisodeRepository(db)
    events, commands = EventRepository(db), CommandRepo(db)
    sync = HistorySynchronizer(HistoryReader(client), history)
    proj = HistoryProjection(history, episodes, events, commands=commands)
    cap = HistoryCapture(history, episodes, events=events, commands=commands, projection=proj)
    return history, episodes, events, commands, sync, cap


async def _sync_and_capture(
    sync: HistorySynchronizer,
    cap: HistoryCapture,
    client: AsterClient,
    scope: HistoryScope,
    window: Window,
    *,
    refresh_end: bool = False,
):
    await sync.sync_fills(scope, SYMBOL, window)
    await sync.sync_income(scope, window)
    cap_win = Window(window.start, int(time.time() * 1000)) if refresh_end else window
    stored, published = await cap.capture_and_publish(
        scope, SYMBOL, cap_win, snapshots=client, synchronizer=sync, notify_eligible=True
    )
    return stored, published, cap_win


async def _is_filled(client: AsterClient, order_id: int) -> bool:
    fresh = await client.query_order(ACCOUNT, SYMBOL, order_id=order_id)
    return fresh is not None and str(fresh.status) in {"FILLED", "PARTIALLY_FILLED"}


async def _failsafe_flatten(
    executor: Executor, client: AsterClient, recorder: _RecordingClient, prefix: str, hedge: bool
) -> None:
    for order in await client.open_orders(ACCOUNT, SYMBOL):
        with contextlib.suppress(AsterError):
            await client.cancel_order(
                ACCOUNT, SYMBOL, orig_client_order_id=str(order.client_order_id)
            )
    for leg, qty in leg_qtys(await client.position_risk(ACCOUNT, SYMBOL), symbol=SYMBOL).items():
        if qty == 0:
            continue
        payload = {
            "symbol": SYMBOL,
            "side": (Side.SELL if qty > 0 else Side.BUY).value,
            "type": "MARKET",
            "quantity": format(abs(qty), "f"),
            **_close_mode_extras(hedge=hedge, leg=leg),
            "newOrderRespType": "RESULT",
        }
        coid = f"{prefix}-{leg}"
        await executor.submit(
            _plan(coid, ExecutionAction(ActionKind.MARKET_CLOSE, SYMBOL, payload, coid, None, 1)),
            client=recorder,
        )
    await wait_flat(client, ACCOUNT, symbol=SYMBOL, timeout_s=POLL_TIMEOUT_S)
    leftovers = await client.open_orders(ACCOUNT, SYMBOL)
    assert leftovers == [], f"open orders left behind: {leftovers}"


@pytest.fixture
async def live(tmp_path: Path):
    settings = Settings()
    if "testnet" not in settings.rest_base_url.lower():
        pytest.fail("signed tests are restricted to testnet")
    history_path, extra_dbs = tmp_path / "history.sqlite3", []
    async with (
        Database(settings.db_path) as creds_db,
        Database(history_path) as history_db,
        httpx.AsyncClient(timeout=httpx.Timeout(20.0)) as http,
    ):
        await history_db.migrate()
        creds = SqliteCredentials(creds_db, settings.encryption_key_bytes())
        await creds.load()
        if ACCOUNT not in creds.account_ids():
            pytest.skip(f"{ACCOUNT} credentials are not imported")
        limiter = RateLimits(
            settings.weight_limit_per_min,
            settings.orders_limit_per_min,
            settings.orders_limit_per_10s,
        )
        client = AsterClient(
            http, settings.rest_base_url, limiter, creds, creds, NonceStore(creds_db)
        )
        try:
            yield settings, client, history_db, history_path, extra_dbs
        finally:
            for extra in extra_dbs:
                await extra.close()


async def test_s16_lifecycle_open_increase_partial_close(live):
    _settings, client, history_db, history_path, extra_dbs = live
    hedge = await client.get_position_mode(ACCOUNT)
    pside = PosSide.LONG if hedge else PosSide.BOTH
    if any(leg_qtys(await client.position_risk(ACCOUNT, SYMBOL), symbol=SYMBOL).values()):
        pytest.skip(f"{ACCOUNT} is not flat on {SYMBOL}")
    if await client.open_orders(ACCOUNT, SYMBOL):
        pytest.skip(f"{ACCOUNT} has open orders on {SYMBOL}: possibly managed elsewhere")
    probe_now = int(time.time() * 1000)
    if await client.user_trades(
        ACCOUNT, SYMBOL, start_time=probe_now - 300_000, end_time=probe_now
    ):
        pytest.skip(f"{ACCOUNT} traded in the last 5 minutes: possibly managed elsewhere")
    usdt = next(
        (D(str(b.available_balance)) for b in await client.balance(ACCOUNT) if b.asset == "USDT"),
        D("0"),
    )
    if usdt < D("100"):
        pytest.skip(f"{ACCOUNT} testnet faucet is too low ({usdt} USDT free)")

    tag, t0 = f"s16-{int(time.time())}", int(time.time() * 1000) - 120_000
    await AccountRepo(history_db).upsert(ACCOUNT, "follower", ACCOUNT, "0x" + "2" * 40)
    scope = HistoryScope(ACCOUNT, "testnet")
    history, episodes, events, commands, synchronizer, capture = _build_history(history_db, client)

    async def observe(account_id: str, key: str, kind: str, order) -> None:
        observed = getattr(order, "update_time", None)
        await history.observe_order(
            HistoryScope(account_id, "testnet"),
            order,
            kind=kind,
            command_key=key,
            observed_at=int(observed) if observed is not None else int(time.time() * 1000),
        )

    recorder = _RecordingClient(client)
    executor = Executor(
        lambda _aid: client, commands, OrderLinkRepo(history_db), {}, order_observer=observe
    )
    window = Window(t0, int(time.time() * 1000))

    async def capture_until(predicate, *, timeout_s: float = 24.0):
        nonlocal window
        last, deadline = (), time.monotonic() + timeout_s
        while True:
            window = Window(t0, int(time.time() * 1000))
            last, _ = await capture.capture_and_publish(
                scope,
                SYMBOL,
                window,
                snapshots=client,
                synchronizer=synchronizer,
                notify_eligible=True,
            )
            if last and predicate(last[0].episode):
                return last
            if time.monotonic() > deadline:
                raise TimeoutError(f"scheduled capture did not prove the step: {last}")
            await asyncio.sleep(3.0)

    async def place_stop(executor_obj, commands_obj, qty: D, stop_price: str, coid: str):
        payload = {
            "symbol": SYMBOL,
            "side": Side.SELL.value,
            "type": "STOP_MARKET",
            "quantity": format(qty, "f"),
            "stopPrice": stop_price,
            **_close_mode_extras(hedge=hedge, leg=pside.value),
            "workingType": "MARK_PRICE",
            "newOrderRespType": "ACK",
        }
        action = ExecutionAction(ActionKind.PLACE_STOP, SYMBOL, payload, coid, None, 1)
        (result,) = await executor_obj.submit(_plan(coid, action), client=recorder)
        if result.status != "CONFIRMED":
            return result, None
        row = await commands_obj.get(result.command_key)
        assert row is not None
        return result, str(row["client_order_id"])

    async def submit(kind: ActionKind, side: Side, qty: D, coid: str):
        (result,) = await executor.submit(
            _plan(coid, _market_action(kind, side, qty, coid, pside)), client=recorder
        )
        assert result.status == "CONFIRMED", f"{coid} did not confirm: {result}"
        stored_row = await commands.get(result.command_key)
        assert stored_row is not None
        seen = await client.query_order(
            ACCOUNT, SYMBOL, orig_client_order_id=str(stored_row["client_order_id"])
        )
        assert seen is not None and int(seen.order_id) in recorder.order_ids, (
            f"{coid} confirmed without an exchange order"
        )
        return result

    stop_coid = f"{tag}-stop"
    try:
        await submit(ActionKind.MARKET_OPEN, Side.BUY, QTY, f"{tag}-open-a")
        await wait_qty(client, ACCOUNT, QTY, symbol=SYMBOL, timeout_s=POLL_TIMEOUT_S)
        (opened,) = await capture_until(lambda ep: ep.remaining_qty == QTY and ep.closed_at is None)

        await submit(ActionKind.MARKET_OPEN, Side.BUY, QTY, f"{tag}-open-b")
        await wait_qty(client, ACCOUNT, QTY * 2, symbol=SYMBOL, timeout_s=POLL_TIMEOUT_S)
        (increased,) = await capture_until(lambda ep: ep.remaining_qty == QTY * 2)
        assert increased.episode.public_ref == opened.episode.public_ref

        stop_res, stop_exchange_coid = await place_stop(
            executor, commands, QTY * 2, "1000", stop_coid
        )
        assert stop_res.status == "CONFIRMED"
        assert stop_exchange_coid is not None and stop_exchange_coid != stop_coid
        live_stop = await client.query_order(
            ACCOUNT, SYMBOL, orig_client_order_id=stop_exchange_coid
        )
        assert live_stop is not None and str(live_stop.status) == "NEW"
        live_stop_id = int(live_stop.order_id)
        assert any(
            int(o.order_id) == live_stop_id for o in await client.open_orders(ACCOUNT, SYMBOL)
        )
        placed = await history.protection_observations(scope, SYMBOL, t0, int(time.time() * 1000))
        assert any(r["command_key"] == stop_res.command_key for r in placed)

        cancel_res = await executor.submit(
            _plan(f"{tag}-stop-cancel", _cancel_action(f"{tag}-stop-cancel", stop_exchange_coid)),
            client=recorder,
        )
        assert cancel_res[0].status == "CONFIRMED"
        after_cancel = await client.query_order(
            ACCOUNT, SYMBOL, orig_client_order_id=stop_exchange_coid
        )
        assert after_cancel is None or str(after_cancel.status) in {"CANCELED", "EXPIRED"}
        assert all(
            int(o.order_id) != live_stop_id for o in await client.open_orders(ACCOUNT, SYMBOL)
        )

        await submit(ActionKind.MARKET_CLOSE, Side.SELL, QTY, f"{tag}-reduce")
        await wait_qty(client, ACCOUNT, QTY, symbol=SYMBOL, timeout_s=POLL_TIMEOUT_S)
        (reduced,) = await capture_until(lambda ep: ep.remaining_qty == QTY)
        assert reduced.episode.public_ref == opened.episode.public_ref

        recorder.fail_post_send_once = True
        await submit(ActionKind.MARKET_CLOSE, Side.SELL, QTY, f"{tag}-close")
        await wait_flat(client, ACCOUNT, symbol=SYMBOL, timeout_s=POLL_TIMEOUT_S)
        (closed_step,) = await capture_until(lambda ep: ep.closed_at is not None)
        assert closed_step.episode.public_ref == opened.episode.public_ref
    finally:
        await _failsafe_flatten(executor, client, recorder, f"{tag}-failsafe", hedge)
    await asyncio.sleep(8.0)

    journal_kinds = {
        row["kind"]
        for row in await history_db.fetchall(
            "SELECT DISTINCT kind FROM execution_commands WHERE account_id=?", (ACCOUNT,)
        )
    }
    assert {"MARKET_OPEN", "MARKET_CLOSE", "PLACE_STOP", "CANCEL_ORDER"} <= journal_kinds

    _, published, window = await _sync_and_capture(
        synchronizer, capture, client, scope, Window(t0, int(time.time() * 1000)), refresh_end=True
    )
    assert t0 <= published.start <= published.end, published
    assert published.end >= window.end - 300_000, published

    stored_fills = await history_db.fetchall(_FILLS_SINCE, (ACCOUNT, SYMBOL, t0))
    ours = [r for r in stored_fills if int(str(r["order_id"])) in recorder.order_ids]
    assert len(ours) >= 4, "all lifecycle fills must be imported"
    boundary_before = await episodes.load_boundary(scope, SYMBOL)

    closed, _ = await episodes.list_closed(scope, symbol=SYMBOL, limit=50)
    assert len(closed) == 1, "one closed episode holds every size change"
    ref = closed[0].episode.public_ref
    detail_episode = (await episodes.get(scope, ref)).episode

    fills_before, events_before = len(stored_fills), len(await events.list_owned(scope))
    await history_db.close()
    history_db2 = Database(history_path)
    await history_db2.connect()
    extra_dbs.append(history_db2)
    try:
        _, episodes2, events2, _, sync2, cap2 = _build_history(history_db2, client)
        restated, _, _ = await _sync_and_capture(sync2, cap2, client, scope, window)
        assert [s.episode.public_ref for s in restated] == [ref]
        boundary_after = await episodes2.load_boundary(scope, SYMBOL)
        assert boundary_after is not None
        assert boundary_after.seeds == boundary_before.seeds
        assert boundary_after.mode == boundary_before.mode
        assert boundary_after.cutoff_ms >= boundary_before.cutoff_ms
        assert len(await history_db2.fetchall(_FILLS_SINCE, (ACCOUNT, SYMBOL, t0))) == fills_before
        assert len(await events2.list_owned(scope)) == events_before
    finally:
        history_db = history_db2

    live_fills = await client.user_trades(ACCOUNT, SYMBOL, start_time=t0, end_time=window.end)
    mine = [f for f in live_fills if f.time >= t0 and int(f.order_id) in recorder.order_ids]
    assert len(mine) >= 4
    exchange_gross = sum((D(str(f.realized_pnl)) for f in mine if f.side == "SELL"), D("0"))
    assert D(str(detail_episode.realized_pnl_gross)) == exchange_gross
    live_income = await client.income_history(ACCOUNT, start_time=t0, end_time=window.end)
    fill_fees = sum(
        (abs(D(str(f.commission))) for f in mine if f.commission_asset == "USDT"), D("0")
    )
    income_fees = sum(
        (
            abs(D(str(i.income)))
            for i in live_income
            if i.income_type == "COMMISSION" and i.asset == "USDT" and i.time >= t0
        ),
        D("0"),
    )
    assert fill_fees > 0 and income_fees == fill_fees
    money = account_episode(
        detail_episode,
        [f for f in live_fills if f.time >= t0],
        [i for i in live_income if i.time >= t0],
        proof=AccountingProof(),
    )
    assert money.gross == exchange_gross
    if money.net is None:
        assert money.issues, "net gap must name its concrete cause"
    else:
        assert not money.issues

    await AccountRepo(history_db).upsert(ACCOUNT, "follower", ACCOUNT, "0x" + "0" * 39 + "1")
    await TelegramUserRepo(history_db).upsert(USER_ID, 9001, account_id=ACCOUNT)
    await SettingsRepo(history_db).upsert_policy(
        RiskPolicy(D("0.01"), 3, D("0.02"), enabled=True, allow_new_entries=True), ACCOUNT
    )
    runtime: Any = _LiveRuntime(history_db)
    service: Any = UserApplicationService(runtime, admin_ids=[100], testnet_check=True)
    app_settings = Settings(encryption_key="00" * 32, telegram_bot_token=HTTP_TOKEN)
    http_client = TestClient(TestServer(create_miniapp_app(app_settings, service)))
    try:
        await http_client.start_server()
        headers = auth_headers(USER_ID, token=HTTP_TOKEN)

        async def post_ok(path: str, payload: dict) -> dict:
            resp = await http_client.post(path, json=payload, headers=headers)
            assert resp.status == 200
            return await resp.json()

        trades_body = await post_ok("/miniapp/api/trades", {"period": "all"})
        assert any(i["trade_ref"] == ref for i in trades_body["items"])
        assert (await post_ok("/miniapp/api/trade", {"trade_ref": ref}))["trade"][
            "trade_ref"
        ] == ref
        assert (await post_ok("/miniapp/api/trade/events", {"trade_ref": ref}))["events"], (
            "closed trade shows its transitions"
        )
        feed_body = await post_ok("/miniapp/api/activity/feed", {})
        assert any(i["trade_ref"] == ref for i in feed_body["items"])
    finally:
        await http_client.close()

    detail = await service.trade(USER_ID, ref)
    router = NotificationRouter(history_db, admin_ids=[100])
    report = await recover_user_events_durable(
        history_db, router, EventRepository(history_db), [scope], rollout_floor_ms=t0
    )
    assert report.recovered >= 1
    row = await history_db.fetchone("SELECT * FROM notification_outbox WHERE trade_ref=?", (ref,))
    assert detail.trade.trade_ref == row["trade_ref"] == ref
    assert detail.trade.executed_qty == "0.002" and row["action"] == "open_trade"

    await AccountRepo(history_db).upsert("foreign", "follower", "foreign", "0x" + "3" * 40)
    await TelegramUserRepo(history_db).upsert(7002, 9002, account_id="foreign")
    assert (await service.trades(7002)).items == ()
    with pytest.raises(TradeUnavailableError):
        await service.trade(7002, ref)

    _, _, _, sl_commands, sl_sync, sl_cap = _build_history(history_db, client)
    sl_executor = Executor(
        lambda _aid: client, sl_commands, OrderLinkRepo(history_db), {}, order_observer=observe
    )
    filters = (await client.exchange_info()).tradable_filters().get(SYMBOL)
    assert filters is not None and filters.tick_size > 0
    sl_start = int(time.time() * 1000)
    try:
        open_coid = f"{tag}-sl-open"
        open_res = await sl_executor.submit(
            _plan(
                open_coid, _market_action(ActionKind.MARKET_OPEN, Side.BUY, QTY, open_coid, pside)
            ),
            client=recorder,
        )
        assert open_res[0].status == "CONFIRMED"
        await wait_qty(client, ACCOUNT, QTY, symbol=SYMBOL, timeout_s=POLL_TIMEOUT_S)
        stop_order_id: int | None = None

        async def mark_now() -> D | None:
            rows = await client.position_risk(ACCOUNT, SYMBOL)
            return next((D(str(p.mark_price)) for p in rows if D(str(p.position_amt)) != 0), None)

        async def cancel_stop(order_id: int, exchange_coid: str, attempt: int) -> bool:
            coid = f"{tag}-sl-cancel-{attempt}"
            cancel_res = await sl_executor.submit(
                _plan(coid, _cancel_action(coid, exchange_coid)), client=recorder
            )
            if cancel_res[0].status == "CONFIRMED":
                return False
            if await _is_filled(client, order_id):
                return True
            assert cancel_res[0].status == "CONFIRMED", cancel_res[0]
            return False

        overall_deadline, attempt = time.monotonic() + 600.0, 0
        while stop_order_id is None and time.monotonic() < overall_deadline:
            mark = await mark_now()
            assert mark is not None and mark > 0
            stop_price = (mark / filters.tick_size).to_integral_value(
                rounding=ROUND_DOWN
            ) * filters.tick_size
            if stop_price >= mark:
                stop_price -= filters.tick_size
            res, exchange_coid = await place_stop(
                sl_executor, sl_commands, QTY, format(stop_price, "f"), f"{tag}-sl-stop-{attempt}"
            )
            if exchange_coid is None:
                assert res.status == "FAILED", res.status
                attempt += 1
                await asyncio.sleep(1.0)
                continue
            order = await client.query_order(ACCOUNT, SYMBOL, orig_client_order_id=exchange_coid)
            assert order is not None
            order_id = int(order.order_id)
            print(f"SL attempt {attempt}: stop {stop_price} order {order_id} (mark {mark})")
            deadline = time.monotonic() + 75.0
            while time.monotonic() < deadline:
                if await _is_filled(client, order_id):
                    stop_order_id = order_id
                    break
                live_mark = await mark_now()
                if live_mark is not None and live_mark - stop_price > filters.tick_size * 2:
                    break
                await asyncio.sleep(2.0)
            if stop_order_id is not None:
                break
            await asyncio.sleep(5.0)
            if await _is_filled(client, order_id) or await cancel_stop(
                order_id, exchange_coid, attempt
            ):
                stop_order_id = order_id
                break
            attempt += 1
        print(f"SL fill: order {stop_order_id} after {attempt} re-place(s)")
        assert stop_order_id is not None, "no SL fill evidence on the dedicated account"
        await wait_flat(client, ACCOUNT, symbol=SYMBOL, timeout_s=POLL_TIMEOUT_S)
        sl_trades = await client.user_trades(
            ACCOUNT, SYMBOL, start_time=sl_start - 5_000, end_time=int(time.time() * 1000)
        )
        assert any(int(t.order_id) == stop_order_id for t in sl_trades), "SL has no fill"
        sl_stored, _, _ = await _sync_and_capture(
            sl_sync, sl_cap, client, scope, Window(sl_start - 5_000, int(time.time() * 1000))
        )
        sl_fill_rows = await history_db.fetchall(_FILLS_SINCE, (ACCOUNT, SYMBOL, sl_start - 5_000))
        assert any(int(str(r["order_id"])) == stop_order_id for r in sl_fill_rows)
        assert any(s.episode.closed_at is not None for s in sl_stored)
    finally:
        await _failsafe_flatten(sl_executor, client, recorder, f"{tag}-sl-failsafe", hedge)
