"""Live acceptance: a dead follower socket must never read as live."""

from __future__ import annotations

import asyncio
import contextlib
import os
import time
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import httpx
import pytest
from websockets.asyncio.client import connect as ws_connect

from copytradeaster.aster.rate_limits import RateLimits
from copytradeaster.aster.trading_api import AsterClient
from copytradeaster.aster.user_stream import UserStream
from copytradeaster.config import Settings
from copytradeaster.credentials.service import SqliteCredentials
from copytradeaster.miniapp.live import MiniAppLiveRuntime
from copytradeaster.storage.database import Database
from copytradeaster.storage.repositories import NonceStore
from copytradeaster.trading.coordinator import FollowerRuntime
from tests.testnet.support.live_matrix import wait_for

pytestmark = pytest.mark.testnet

ACCOUNT = os.environ.get("STREAM_HEALTH_ACCOUNT", "copyc2")
BOUNDARY_DELAY_S = 8.0
CONNECT_TIMEOUT_S = 45.0
LADDER_ROUNDS = 4
LADDER_TIMEOUT_S = 90.0


async def _noop() -> None:
    pass


class _ConnectProxy:
    def __init__(self) -> None:
        self._server: asyncio.Server | None = None
        self._writers: set[asyncio.StreamWriter] = set()

    async def start(self) -> None:
        self._server = await asyncio.start_server(self._handle, "127.0.0.1", 0)

    @property
    def url(self) -> str:
        assert self._server is not None and self._server.sockets
        return f"http://127.0.0.1:{self._server.sockets[0].getsockname()[1]}"

    async def stop(self) -> None:
        self.drop()
        if self._server is not None:
            self._server.close()
            await self._server.wait_closed()

    def drop(self) -> int:
        writers, self._writers = list(self._writers), set()
        for writer in writers:
            with contextlib.suppress(Exception):
                writer.close()
        return len(writers)

    async def _handle(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        self._writers.add(writer)
        up_writer: asyncio.StreamWriter | None = None
        try:
            with contextlib.suppress(Exception):
                req = (await asyncio.wait_for(reader.readline(), timeout=10.0)).decode("latin-1")
                parts = req.split()
                if len(parts) < 2 or parts[0].upper() != "CONNECT":
                    return
                host, _, port_text = parts[1].rpartition(":")
                while await asyncio.wait_for(reader.readline(), timeout=10.0) not in (b"\r\n", b""):
                    pass
                up_reader, up_writer = await asyncio.open_connection(host, int(port_text))
                self._writers.add(up_writer)
                writer.write(b"HTTP/1.1 200 Connection Established\r\n\r\n")
                await writer.drain()
                await asyncio.gather(
                    self._pump(reader, up_writer),
                    self._pump(up_reader, writer),
                    return_exceptions=True,
                )
        finally:
            for w in (writer, up_writer):
                if w is not None:
                    self._writers.discard(w)
                    with contextlib.suppress(Exception):
                        w.close()

    @staticmethod
    async def _pump(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        with contextlib.suppress(Exception):
            while chunk := await reader.read(65536):
                writer.write(chunk)
                await writer.drain()


class _Snapshots:
    def __init__(self) -> None:
        self._cb = None
        self.marks: dict = {}

    def subscribe(self, cb):
        self._cb = cb
        return lambda: setattr(self, "_cb", None)

    def apply_mark_prices(self, prices) -> None:
        self.marks = dict(prices)


class _Coordinator:
    def __init__(self, delay_s: float) -> None:
        self._delay_s = delay_s
        self.started: list[float] = []

    async def snapshot_follower(self, _runtime: FollowerRuntime) -> None:
        self.started.append(time.monotonic())
        await asyncio.sleep(self._delay_s)


class _RecordingClient:
    def __init__(self, inner: AsterClient) -> None:
        self._inner = inner
        self.listen_keys: list[float] = []

    def __getattr__(self, name: str):
        return getattr(self._inner, name)

    async def start_listen_key(self, account_id: str) -> str:
        key = await self._inner.start_listen_key(account_id)
        self.listen_keys.append(time.monotonic())
        return key

    async def close_listen_key(self, _account_id: str) -> None:
        pass


@pytest.fixture
async def live(tmp_path: Path):
    settings = Settings()
    if "testnet" not in settings.rest_base_url.lower():
        pytest.fail("signed tests are restricted to testnet")
    async with (
        Database(settings.db_path) as creds_db,
        Database(tmp_path / "stream-health.sqlite3") as scratch,
        httpx.AsyncClient(timeout=httpx.Timeout(20.0)) as http,
    ):
        await scratch.migrate()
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
        yield settings, client, scratch


async def test_dead_socket_never_reads_live_and_backoff_grows(live):
    settings, client, scratch = live
    proxy = _ConnectProxy()
    await proxy.start()
    recorder = _RecordingClient(client)
    runtime = FollowerRuntime(account_id=ACCOUNT, client=recorder, identity=None)
    coordinator, snapshots = _Coordinator(BOUNDARY_DELAY_S), _Snapshots()
    registry = SimpleNamespace(
        snapshot=lambda: [runtime], get=lambda aid: runtime if aid == ACCOUNT else None
    )
    app = SimpleNamespace(
        cfg=settings,
        db=scratch,
        follower_registry=registry,
        coordinator=coordinator,
        follower_snapshots=snapshots,
        master_client=recorder,
    )

    def ws_factory(url: str):
        return ws_connect(url, proxy=proxy.url, open_timeout=20.0)

    def tunneled(**kw: Any) -> UserStream:
        return UserStream(**kw, ws_factory=ws_factory)

    hub_runtime = MiniAppLiveRuntime(app, user_stream_factory=tunneled)
    queue, _hello = hub_runtime.hub.subscribe(ACCOUNT)
    events: list[tuple[float, dict]] = []
    reading = asyncio.Event()
    reading.set()

    async def reader() -> None:
        while reading.is_set():
            with contextlib.suppress(TimeoutError):
                events.append((time.monotonic(), await asyncio.wait_for(queue.get(), timeout=0.5)))

    reader_task = asyncio.create_task(reader())

    def health_events(health: str, *, after: float | None = None) -> list[float]:
        return [
            t
            for t, e in events
            if e.get("type") == "health"
            and e.get("health") == health
            and (after is None or t > after)
        ]

    async def _poll(cond, timeout_s: float, what: str, interval: float = 0.1) -> None:
        async def _check() -> bool:
            return bool(cond())

        await wait_for(_check, timeout_s, what, interval=interval)

    await hub_runtime.start()
    try:
        await _poll(lambda: health_events("live"), CONNECT_TIMEOUT_S, "health live", interval=0.2)
        assert snapshots.marks, "the REST quote fallback never published a mark"
        assert coordinator.started, "the connected boundary never ran"

        proxy.drop()
        await _poll(
            lambda: health_events("reconnecting"), 20.0, "health reconnecting", interval=0.2
        )
        next_boundary = len(coordinator.started) + 1
        await _poll(lambda: len(coordinator.started) >= next_boundary, 25.0, "next boundary")
        keys_before, kill_at = len(recorder.listen_keys), time.monotonic()
        await asyncio.sleep(0.5)
        proxy.drop()
        await asyncio.sleep(BOUNDARY_DELAY_S + 8.0)
        next_key_at = next((t for t in recorder.listen_keys[keys_before:] if t > kill_at), None)
        assert next_key_at is not None, "the stream never reconnected"
        false_live = [
            t for t in health_events("live", after=kill_at) if t < next_key_at + BOUNDARY_DELAY_S
        ]
        assert not false_live, (
            "health read live while the socket that owned the boundary was dead: "
            f"live at {[round(t - kill_at, 2) for t in false_live]}s after the cut"
        )
        assert health_events("live"), "the stream never reported live at all"

        proxy.drop()
        await _poll(
            lambda: health_events("reconnecting"), 20.0, "health reconnecting", interval=0.2
        )
        last_health = [e for _, e in events if e.get("type") == "health"][-1]
        assert last_health["health"] == "reconnecting", last_health

        await hub_runtime.stop()
        recorder.listen_keys.clear()
        stream = UserStream(
            client=recorder,
            account_id=ACCOUNT,
            ws_base=settings.ws_user_base,
            keepalive_min=settings.listenkey_keepalive_min,
            on_event=lambda _e: _noop(),
            on_reconnect=_noop,
            ws_factory=ws_factory,
        )
        stream_stop = asyncio.Event()
        stream_task = asyncio.create_task(stream.run(stream_stop))
        try:
            ladder: list[float] = []
            deadline = time.monotonic() + LADDER_TIMEOUT_S
            for _ in range(LADDER_ROUNDS):
                target = len(recorder.listen_keys) + 1
                await _poll(
                    lambda t=target: len(recorder.listen_keys) >= t,
                    max(deadline - time.monotonic(), 1.0),
                    f"{target} listenKeys",
                )
                ladder.append(recorder.listen_keys[-1])
                await asyncio.sleep(0.8)
                proxy.drop()
            spans = [b - a for a, b in zip(ladder, ladder[1:], strict=False)]
            assert len(spans) == LADDER_ROUNDS - 1, spans
            assert spans[-1] >= 3.0, f"reconnect backoff stayed near the base interval: {spans}"
            assert spans[-1] > spans[0] + 0.8, f"reconnect backoff did not grow: {spans}"
        finally:
            stream_stop.set()
            stream_task.cancel()
            await asyncio.gather(stream_task, return_exceptions=True)
    finally:
        reading.clear()
        reader_task.cancel()
        await asyncio.gather(reader_task, return_exceptions=True)
        with contextlib.suppress(Exception):
            await hub_runtime.stop()
        await proxy.stop()
