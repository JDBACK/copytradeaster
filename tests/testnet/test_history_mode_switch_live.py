"""Live acceptance: a real HEDGE <-> ONE_WAY switch preserves published history across books."""

from __future__ import annotations

import asyncio
import contextlib
import os
import time
from decimal import Decimal as D
from pathlib import Path

import httpx
import pytest

from copytradeaster.aster.rate_limits import RateLimits
from copytradeaster.aster.trading_api import AsterClient, AsterError, PlaceOrderRequest
from copytradeaster.config import Settings
from copytradeaster.credentials.service import SqliteCredentials
from copytradeaster.domain.models import PosSide, Side
from copytradeaster.history.capture import HistoryCapture
from copytradeaster.history.projection import HistoryProjection
from copytradeaster.history.reader import HistoryReader, Window
from copytradeaster.history.sync import HistorySynchronizer
from copytradeaster.storage.database import Database
from copytradeaster.storage.episodes import EpisodeRepository
from copytradeaster.storage.events import EventRepository
from copytradeaster.storage.history import HistoryRepository, HistoryScope
from copytradeaster.storage.repositories import AccountRepo, CommandRepo, NonceStore
from tests.testnet.support.live_acceptance import flatten, leg_qtys, place, wait_flat, wait_qty
from tests.testnet.support.live_matrix import wait_for

pytestmark = pytest.mark.testnet

ACCOUNT = os.environ.get("MODE_SWITCH_ACCOUNT", "copyc2")
SYMBOL, QTY = "BTCUSDT", D("0.001")
POLL_TIMEOUT_S, CAPTURE_TIMEOUT_S, QUIET_GAP_S = 90.0, 60.0, 65.0
RECENT_TRADES_MS = int(os.environ.get("MODE_SWITCH_QUIET_MS", "300000"))
MIN_FREE_USDT, PNL_TOLERANCE = D("100"), D("0.00000001")

_FILLS_SQL = (
    "SELECT exchange_trade_id, position_side, side, qty, realized_pnl, executed_at "
    "FROM follower_fills WHERE account_id=? AND environment=? AND symbol=? "
    "AND executed_at BETWEEN ? AND ? ORDER BY executed_at, exchange_trade_id"
)
_UNALLOCATED_SQL = (
    "SELECT f.exchange_trade_id, f.position_side, f.realized_pnl FROM follower_fills f "
    "WHERE f.account_id=? AND f.environment=? AND f.symbol=? "
    "AND f.executed_at BETWEEN ? AND ? AND NOT EXISTS ("
    "SELECT 1 FROM follower_episode_allocations a WHERE a.account_id=f.account_id "
    "AND a.environment=f.environment AND a.symbol=f.symbol "
    "AND a.exchange_trade_id=f.exchange_trade_id) "
    "ORDER BY f.executed_at, f.exchange_trade_id"
)


def _market_req(
    side: Side, pside: PosSide, coid: str, *, reduce_only: bool = False
) -> PlaceOrderRequest:
    return PlaceOrderRequest(
        SYMBOL,
        side,
        "MARKET",
        QTY,
        reduce_only=reduce_only,
        position_side=pside,
        new_order_resp_type="RESULT",
        new_client_order_id=coid[:36],
    )


async def _mode_is(client: AsterClient, hedge: bool) -> bool:
    return (await client.get_position_mode(ACCOUNT)) is hedge


@pytest.fixture
async def live(tmp_path: Path):
    settings = Settings()
    if "testnet" not in settings.rest_base_url.lower():
        pytest.fail("signed tests are restricted to testnet")
    async with (
        Database(settings.db_path) as creds_db,
        Database(tmp_path / "mode-switch.sqlite3") as history_db,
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
        yield settings, client, history_db


async def test_real_mode_switch_publishes_both_books(live):
    _settings, client, history_db = live

    original_hedge = await client.get_position_mode(ACCOUNT)
    if any(leg_qtys(await client.position_risk(ACCOUNT, SYMBOL), symbol=SYMBOL).values()):
        pytest.skip(f"{ACCOUNT} is not flat on {SYMBOL}")
    if await client.open_orders(ACCOUNT, SYMBOL):
        pytest.skip(f"{ACCOUNT} has open orders on {SYMBOL}: possibly managed elsewhere")
    probe_now = int(time.time() * 1000)
    if await client.user_trades(
        ACCOUNT, SYMBOL, start_time=probe_now - RECENT_TRADES_MS, end_time=probe_now
    ):
        pytest.skip(f"{ACCOUNT} traded in the last 5 minutes: possibly managed elsewhere")
    free_usdt = next(
        (D(str(b.available_balance)) for b in await client.balance(ACCOUNT) if b.asset == "USDT"),
        D("0"),
    )
    if free_usdt < MIN_FREE_USDT:
        pytest.skip(f"{ACCOUNT} testnet faucet is too low ({free_usdt} USDT free)")

    await AccountRepo(history_db).upsert(ACCOUNT, "follower", ACCOUNT, "0x" + "2" * 40)
    commands, scope = CommandRepo(history_db), HistoryScope(ACCOUNT, "testnet")
    history, episodes, events = (
        HistoryRepository(history_db),
        EpisodeRepository(history_db),
        EventRepository(history_db),
    )
    synchronizer = HistorySynchronizer(HistoryReader(client), history)
    capture = HistoryCapture(
        history,
        episodes,
        events=events,
        commands=commands,
        projection=HistoryProjection(history, episodes, events, commands=commands),
    )
    t0 = int(time.time() * 1000) - 120_000

    async def set_mode(hedge: bool) -> None:
        if await _mode_is(client, hedge):
            return
        try:
            await client.set_position_mode(ACCOUNT, hedge)
        except AsterError as exc:
            if exc.code != -4059 and not await _mode_is(client, hedge):
                raise
        await wait_for(lambda: _mode_is(client, hedge), 30.0, f"position mode hedge={hedge}")

    async def capture_until(predicate, *, timeout_s: float = CAPTURE_TIMEOUT_S):
        deadline, last = time.monotonic() + timeout_s, ()
        while True:
            last, _ = await capture.capture_and_publish(
                scope,
                SYMBOL,
                Window(t0, int(time.time() * 1000)),
                snapshots=client,
                synchronizer=synchronizer,
                notify_eligible=True,
            )
            if last and predicate(last):
                return last
            if time.monotonic() > deadline:
                raise TimeoutError(f"capture did not prove the step: {last}")
            await asyncio.sleep(3.0)

    async def run_book(
        tag: str,
        side: PosSide,
        hedge: bool,
        expected_legs: set[str],
        *,
        quiet_before_capture: bool = False,
        exclude_ref: str | None = None,
        check_fills_label: str | None = None,
    ):
        await set_mode(hedge)
        mark_ms = int(time.time() * 1000)
        open_side = Side.BUY if side in {PosSide.LONG, PosSide.BOTH} else Side.SELL
        close_side = Side.SELL if open_side is Side.BUY else Side.BUY
        await place(client, ACCOUNT, _market_req(open_side, side, f"msw-{tag}-o-{mark_ms}"))
        await wait_qty(client, ACCOUNT, QTY, symbol=SYMBOL, timeout_s=POLL_TIMEOUT_S)
        await place(
            client,
            ACCOUNT,
            _market_req(close_side, side, f"msw-{tag}-c-{mark_ms}", reduce_only=not hedge),
        )
        await wait_flat(client, ACCOUNT, symbol=SYMBOL, timeout_s=POLL_TIMEOUT_S)
        if quiet_before_capture:
            await asyncio.sleep(QUIET_GAP_S)
        stored = await capture_until(
            lambda rows: any(
                r.episode.position_side is side
                and r.episode.closed_at is not None
                and r.episode.public_ref != exclude_ref
                for r in rows
            )
        )
        matches = [
            s.episode
            for s in stored
            if s.episode.position_side is side
            and s.episode.closed_at is not None
            and s.episode.public_ref != exclude_ref
        ]
        assert matches, f"no closed {side.value} episode published: {stored}"
        episode = max(matches, key=lambda ep: ep.closed_at or 0)
        fills = []
        if check_fills_label is not None:
            fills = await history_db.fetchall(
                _FILLS_SQL, (ACCOUNT, scope.environment, SYMBOL, mark_ms, int(time.time() * 1000))
            )
            assert fills, f"no {check_fills_label} fills were imported"
            assert {row["position_side"] for row in fills} == {side.value}
            gross = sum((D(row["realized_pnl"]) for row in fills), D("0"))
            assert abs(episode.realized_pnl_gross - gross) <= PNL_TOLERANCE
        latest = await episodes.load_boundary(scope, SYMBOL)
        assert latest is not None
        assert {leg.value for leg in latest.seed_map()} == expected_legs
        return episode, fills, latest, mark_ms

    async def assert_no_unallocated() -> None:
        rows = await history_db.fetchall(
            _UNALLOCATED_SQL, (ACCOUNT, scope.environment, SYMBOL, t0, int(time.time() * 1000))
        )
        assert not rows, f"fills without an episode allocation: {rows}"

    try:
        hedge_ep, _, _, _ = await run_book(
            "h1",
            PosSide.LONG,
            True,
            {"LONG", "SHORT"},
            quiet_before_capture=True,
            check_fills_label="HEDGE",
        )
        hedge_ref = hedge_ep.public_ref

        await set_mode(False)
        assert await _mode_is(client, False)
        one_way_ep, one_way_fills, latest, _ = await run_book(
            "w1", PosSide.BOTH, False, {"BOTH"}, check_fills_label="ONE_WAY"
        )
        assert latest.cutoff_ms >= max(int(row["executed_at"]) for row in one_way_fills)
        revision, dirty_from = await history.projection_state(scope, SYMBOL)
        assert revision > 0
        assert dirty_from is None, "the new book advanced dirty without publishing it"
        retired = await episodes.get(scope, hedge_ref)
        assert retired is not None
        assert retired.episode.closed_at == hedge_ep.closed_at
        assert retired.episode.realized_pnl_gross == hedge_ep.realized_pnl_gross
        await assert_no_unallocated()

        await asyncio.sleep(QUIET_GAP_S)
        assert await capture_until(bool), "the accepted ONE_WAY frontier disappeared"

        hedge2, _, _, hedge2_mark = await run_book(
            "h2", PosSide.LONG, True, {"LONG", "SHORT"}, exclude_ref=hedge_ref
        )
        assert hedge2.closed_at is not None and hedge2.closed_at >= hedge2_mark - 5_000
        _, dirty_from = await history.projection_state(scope, SYMBOL)
        assert dirty_from is None
        one_way_retired = await episodes.get(scope, one_way_ep.public_ref)
        assert one_way_retired is not None
        assert one_way_retired.episode.realized_pnl_gross == one_way_ep.realized_pnl_gross
        await assert_no_unallocated()
    finally:
        with contextlib.suppress(Exception):
            await flatten(
                client,
                ACCOUNT,
                bool(await client.get_position_mode(ACCOUNT)),
                "msw-flat",
                symbol=SYMBOL,
            )
        with contextlib.suppress(Exception):
            await wait_flat(client, ACCOUNT, symbol=SYMBOL, timeout_s=30.0)
        with contextlib.suppress(Exception):
            await set_mode(original_hedge)
