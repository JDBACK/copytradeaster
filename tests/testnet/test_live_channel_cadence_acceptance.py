"""Live acceptance: the shipped Mini App live channel against the running bot."""

from __future__ import annotations

import asyncio
import json
import os
import re
import time
from pathlib import Path

import httpx
import pytest
from websockets.asyncio.client import connect
from websockets.exceptions import ConnectionClosed

pytestmark = pytest.mark.testnet

ROOT = Path(__file__).resolve().parents[2]
INIT_STUB = ROOT / "data" / "preview-init.js"
BASE_URL = os.environ.get("MINIAPP_LOCAL_URL", "http://127.0.0.1:8080").rstrip("/")
INIT_DATA_HEADER = "X-Telegram-Init-Data"
READ_WINDOW_S = 20.0
SLOW_WINDOW_S = 12.0
COALESCED_MAX_PER_S = 2.0


def _init_data() -> str:
    if not INIT_STUB.exists():
        pytest.skip("data/preview-init.js is missing; run data/make_preview_init.py first")
    match = re.search(r"initData:\s*[\"']([^\"']+)[\"']", INIT_STUB.read_text(encoding="utf-8"))
    if match is None:
        pytest.skip("data/preview-init.js has no initData field")
    return match.group(1)


@pytest.fixture
async def live_instance():
    async with httpx.AsyncClient(base_url=BASE_URL, timeout=httpx.Timeout(15.0)) as client:
        try:
            probe = await client.get("/miniapp/")
        except httpx.HTTPError:
            pytest.skip(f"no Mini App instance on {BASE_URL}")
        if probe.status_code != 200:
            pytest.skip(f"Mini App instance is not serving on {BASE_URL}")
        headers = {INIT_DATA_HEADER: _init_data()}
        session = await client.post("/miniapp/api/session", headers=headers, json={})
        if session.status_code != 200:
            pytest.fail(
                f"the minted session was rejected ({session.status_code}); "
                "re-mint data/preview-init.js"
            )
        yield client, headers


async def _ticket(client: httpx.AsyncClient, headers: dict[str, str]) -> str:
    response = await client.post("/miniapp/api/live-ticket", headers=headers, json={})
    assert response.status_code == 200, response.text
    body = response.json()
    assert body.get("ticket"), body
    return str(body["ticket"])


async def test_live_channel_coalesces_and_recovers(live_instance):
    client, headers = live_instance
    ticket = await _ticket(client, headers)
    ws_base = f"wss://{BASE_URL[8:]}" if BASE_URL.startswith("https://") else f"ws://{BASE_URL[7:]}"

    async with connect(f"{ws_base}/miniapp/api/live") as socket:
        await socket.send(json.dumps({"type": "auth", "ticket": ticket}))
        hello = json.loads(await asyncio.wait_for(socket.recv(), timeout=10.0))
        assert hello["type"] == "hello" and isinstance(hello["revision"], int), hello

        started = time.monotonic()
        revisions: list[int] = []
        sources: list[str] = []
        while (remaining := READ_WINDOW_S - (time.monotonic() - started)) > 0:
            try:
                raw = await asyncio.wait_for(socket.recv(), timeout=remaining)
            except TimeoutError:
                break
            event = json.loads(raw)
            if event.get("type") == "update":
                revisions.append(int(event["revision"]))
                sources.append(str(event.get("source") or ""))

        assert revisions == sorted(revisions) and len(set(revisions)) == len(revisions), revisions
        assert len(revisions) / READ_WINDOW_S <= COALESCED_MAX_PER_S, (
            f"{len(revisions)} invalidations in {READ_WINDOW_S:g}s: not coalesced"
        )

        positions = await client.post("/miniapp/api/positions", headers=headers, json={})
        assert positions.status_code == 200, positions.text
        if (positions.json().get("data") or {}).get("positions"):
            assert "mark-price" in sources, sources

        before_pause = revisions[-1] if revisions else int(hello["revision"])
        await asyncio.sleep(SLOW_WINDOW_S)
        burst: list[int] = []
        deadline = time.monotonic() + 5.0
        while time.monotonic() < deadline:
            try:
                raw = await asyncio.wait_for(socket.recv(), timeout=0.5)
            except TimeoutError:
                break
            event = json.loads(raw)
            if event.get("type") == "update":
                burst.append(int(event["revision"]))
        assert len(burst) <= 12, f"slow client received a {len(burst)}-event backlog"
        assert burst == sorted(burst), burst
        if burst:
            assert burst[-1] >= before_pause, (before_pause, burst)
        waiter = await asyncio.wait_for(socket.ping(), timeout=5.0)
        await asyncio.wait_for(waiter, timeout=5.0)

    async with httpx.AsyncClient(base_url=BASE_URL, timeout=httpx.Timeout(10.0)) as probe:
        fresh = await probe.post("/miniapp/api/live-ticket", headers=headers, json={})
        assert fresh.status_code == 200 and fresh.json()["ticket"] != ticket, fresh.text
        query_rejected = await probe.get("/miniapp/api/live", params={"ticket": ticket})
        assert query_rejected.status_code == 400, query_rejected.text
        async with connect(f"{ws_base}/miniapp/api/live") as replay_socket:
            await replay_socket.send(json.dumps({"type": "auth", "ticket": ticket}))
            with pytest.raises(ConnectionClosed) as refused:
                await asyncio.wait_for(replay_socket.recv(), timeout=5.0)
        assert refused.value.rcvd is not None and refused.value.rcvd.code == 4001
