"""Live acceptance: quote health is decided per symbol, never globally."""

from __future__ import annotations

import asyncio
import contextlib
import os
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import httpx
import pytest

from copytradeaster.aster.network_profile import AsterNetworkProfile
from copytradeaster.aster.rate_limits import RateLimits
from copytradeaster.aster.trading_api import AsterClient
from copytradeaster.config import Settings
from copytradeaster.miniapp.live import MiniAppLiveRuntime
from copytradeaster.storage.database import Database
from tests.testnet.support.live_matrix import wait_for

pytestmark = pytest.mark.testnet

ACCOUNT = "copyc2"
STEP_TIMEOUT_S = 30.0
MAINNET_SYMBOL = "BTCUSDT"
MAINNET_SILENT_SYMBOL = "ZZZUSDT"


class _Snapshots:
    def __init__(self) -> None:
        self.marks: dict[str, Any] = {}

    def subscribe(self, _callback):
        return lambda: None

    def apply_mark_prices(self, prices) -> None:
        self.marks = dict(prices)


class _RecordingClient:
    def __init__(self, inner: AsterClient) -> None:
        self._inner = inner
        self.mark_calls: list[tuple[str, ...]] = []

    def __getattr__(self, name: str):
        return getattr(self._inner, name)

    async def mark_prices(self, symbols) -> dict:
        self.mark_calls.append(tuple(sorted(str(s).upper() for s in symbols)))
        return await self._inner.mark_prices(symbols)


class _Harness:
    def __init__(self, settings: Settings, db: Database, http: httpx.AsyncClient) -> None:
        self.settings, self.db, self.http = settings, db, http
        self.limiter = RateLimits(
            settings.weight_limit_per_min,
            settings.orders_limit_per_min,
            settings.orders_limit_per_10s,
        )
        self.runtimes: list[MiniAppLiveRuntime] = []

    def build(
        self, base_url: str, ws_user_base: str, symbols: list[str]
    ) -> tuple[MiniAppLiveRuntime, _Snapshots, _RecordingClient]:
        stub: Any = SimpleNamespace()
        client = _RecordingClient(AsterClient(self.http, base_url, self.limiter, stub, stub, stub))
        snapshots = _Snapshots()
        cfg = SimpleNamespace(
            ws_user_base=ws_user_base,
            symbol_whitelist=list(symbols),
            listenkey_keepalive_min=self.settings.listenkey_keepalive_min,
        )
        app = SimpleNamespace(
            cfg=cfg,
            db=self.db,
            master_client=client,
            follower_registry=SimpleNamespace(snapshot=lambda: [], get=lambda _aid: None),
            coordinator=SimpleNamespace(),
            follower_snapshots=snapshots,
        )
        runtime = MiniAppLiveRuntime(app)
        runtime._private_health[ACCOUNT] = True
        self.runtimes.append(runtime)
        return runtime, snapshots, client


@pytest.fixture
async def harness(tmp_path: Path):
    settings = Settings()
    if "testnet" not in settings.rest_base_url.lower():
        pytest.fail("signed tests are restricted to testnet")
    async with (
        Database(tmp_path / "marks.sqlite3") as db,
        httpx.AsyncClient(timeout=httpx.Timeout(15.0)) as http,
    ):
        await db.migrate()
        built = _Harness(settings, db, http)
        try:
            yield built
        finally:
            for runtime in built.runtimes:
                with contextlib.suppress(Exception):
                    await runtime.stop()


async def _wait(pred, what: str) -> None:
    async def _check() -> bool:
        return bool(pred())

    await wait_for(_check, STEP_TIMEOUT_S, what, interval=0.25)


def _drain(queue: asyncio.Queue) -> list[dict]:
    events: list[dict] = []
    while not queue.empty():
        events.append(queue.get_nowait())
    return events


async def test_rest_fallback_covers_every_silent_symbol(harness):
    symbols = list(harness.settings.symbol_whitelist)
    runtime, snapshots, _ = harness.build(
        harness.settings.rest_base_url, harness.settings.ws_user_base, symbols
    )
    queue, hello = runtime.hub.subscribe(ACCOUNT)
    assert hello["health"] == "connecting", hello
    fallback = asyncio.create_task(runtime._run_mark_fallback())
    try:
        await _wait(
            lambda: set(snapshots.marks) == set(symbols),
            "fallback quotes for every whitelisted symbol",
        )
        stamps = {s: runtime._fallback_quotes_at.get(s) for s in symbols}
        assert all(stamp is not None for stamp in stamps.values()), stamps
        assert runtime._quotes_live, "fallback-covered quotes must count as live"
        await _wait(
            lambda: any(e.get("health") == "live" for e in _drain(queue)),
            "a live health verdict once every symbol was covered",
        )
    finally:
        fallback.cancel()
        await asyncio.gather(fallback, return_exceptions=True)


async def test_partial_feed_is_not_reported_as_live(harness):
    if os.environ.get("MARK_PARTIAL_LIVE_MAINNET") != "1":
        pytest.skip("set MARK_PARTIAL_LIVE_MAINNET=1 to read public mainnet marks")
    profile = AsterNetworkProfile.mainnet()
    assert "testnet" not in profile.ws_user_base, profile.ws_user_base
    runtime, snapshots, client = harness.build(
        profile.rest_base_url, profile.ws_user_base, [MAINNET_SYMBOL, MAINNET_SILENT_SYMBOL]
    )
    queue, hello = runtime.hub.subscribe(ACCOUNT)
    stream = asyncio.create_task(runtime._run_market_stream())
    fallback = asyncio.create_task(runtime._run_mark_fallback())
    try:
        await _wait(
            lambda: MAINNET_SYMBOL in runtime._market_frames,
            f"streamed frames for {MAINNET_SYMBOL}",
        )
        await _wait(
            lambda: MAINNET_SYMBOL in snapshots.marks, "coalesced quotes for the streamed symbol"
        )
        stamps = dict(runtime._market_frames)
        assert stamps[MAINNET_SYMBOL] > 0 and MAINNET_SILENT_SYMBOL not in stamps, stamps
        assert runtime._silent_symbols() == [MAINNET_SILENT_SYMBOL]
        assert not runtime._quotes_live, "one dead symbol is a quote outage"

        baseline = len(client.mark_calls)
        await _wait(
            lambda: (
                sum(1 for asked in client.mark_calls[baseline:] if MAINNET_SILENT_SYMBOL in asked)
                >= 2
            ),
            f"the fallback to keep asking for {MAINNET_SILENT_SYMBOL}",
        )
        assert all(MAINNET_SYMBOL not in asked for asked in client.mark_calls[baseline:]), (
            client.mark_calls[baseline:]
        )
        health = [e["health"] for e in _drain(queue) if e.get("type") == "health"]
        assert "live" not in health and hello["health"] == "connecting", (health, hello)
    finally:
        for task in (stream, fallback):
            task.cancel()
        await asyncio.gather(stream, fallback, return_exceptions=True)
