"""Aster V3 user-data WebSocket stream with listenKey rotation and reconnect backoff."""

from __future__ import annotations

import asyncio
import contextlib
import json
import random
import time
from collections.abc import Awaitable, Callable
from typing import Any, NamedTuple

from websockets.asyncio.client import connect as default_ws_factory

from copytradeaster.aster.trading_api import AsterClient
from copytradeaster.logging_utils import get_logger

log = get_logger(__name__)
MAX_SESSION_S, BACKOFF_BASE_S, BACKOFF_MAX_S, STABLE_SESSION_S = 23 * 3600.0, 1.0, 30.0, 30.0
_FIRST = asyncio.FIRST_COMPLETED


class StreamEvent(NamedTuple):
    raw: dict
    received_at: float


async def _cancel_tasks(*tasks: asyncio.Task[Any] | None) -> None:
    if live := [t for t in tasks if t is not None]:
        for t in live:
            t.cancel()
        await asyncio.gather(*live, return_exceptions=True)


class UserStream:
    """Maintains a user-data WebSocket stream, keepalive PUTs, and backoff reconnects."""

    def __init__(
        self,
        client: AsterClient,
        account_id: str,
        ws_base: str,
        keepalive_min: int,
        on_event: Callable[[StreamEvent], Awaitable[None]],
        on_reconnect: Callable[[], Awaitable[None]],
        *,
        on_connected: Callable[[], Awaitable[None]] | None = None,
        on_disconnected: Callable[[], Awaitable[None]] | None = None,
        ws_factory: Callable[[str], Any] | None = None,
        backoff_base_s: float = BACKOFF_BASE_S,
        backoff_max_s: float = BACKOFF_MAX_S,
        max_session_s: float = MAX_SESSION_S,
        stable_session_s: float = STABLE_SESSION_S,
    ) -> None:
        self._client, self._account_id, self._ws_base = client, account_id, ws_base.rstrip("/")
        self._keepalive_s, self._ws_factory = keepalive_min * 60, ws_factory or default_ws_factory
        self._on_event, self._on_reconnect = on_event, on_reconnect
        self._on_connected, self._on_disconnected = on_connected, on_disconnected
        self._backoff_base, self._backoff_max = backoff_base_s, backoff_max_s
        self._max_session_s, self._stable_session_s = max_session_s, stable_session_s

    async def run(self, stop: asyncio.Event) -> None:
        backoff, first = self._backoff_base, True
        while not stop.is_set():
            connected = disconnected = False
            opened_at: float | None = None
            try:
                listen_key = await self._client.start_listen_key(self._account_id)
                async with self._ws_factory(f"{self._ws_base}/{listen_key}") as ws:
                    opened_at = time.monotonic()
                    if not first:
                        await self._safe_cb("on_reconnect", self._on_reconnect)
                    first, connected = False, True
                    # Start recv before on_connected so Aster frames buffered during REST rebuild
                    # are queued with the pre-rebuild generation.
                    sess = asyncio.create_task(self._session(ws, stop))
                    bnd: asyncio.Task[None] | None = None
                    try:
                        if self._on_connected is not None:
                            bnd = asyncio.create_task(self._on_connected())
                            done, _ = await asyncio.wait({sess, bnd}, return_when=_FIRST)
                            if sess in done and not bnd.done():
                                if stop.is_set():
                                    return
                                await self._safe_cb("on_disconnected", self._on_disconnected)
                                disconnected = True
                            await bnd
                        await sess
                    finally:
                        await _cancel_tasks(bnd, sess)
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                log.warning("user stream error: %s", type(exc).__name__)
            finally:
                if connected and not disconnected and not stop.is_set():
                    await self._safe_cb("on_disconnected", self._on_disconnected)
                if opened_at is not None and time.monotonic() - opened_at >= self._stable_session_s:
                    backoff = self._backoff_base
            if stop.is_set():
                break
            with contextlib.suppress(TimeoutError):
                await asyncio.wait_for(stop.wait(), timeout=backoff * random.uniform(1.0, 1.3))
                break
            backoff = min(backoff * 2, self._backoff_max)
        log.info("user stream stopped")

    async def _session(self, ws: Any, stop: asyncio.Event) -> None:
        keepalive = asyncio.create_task(self._keepalive_loop(stop))
        deadline = asyncio.get_running_loop().time() + self._max_session_s
        try:
            while not stop.is_set():
                timeout = max(deadline - asyncio.get_running_loop().time(), 0.1)
                rt, st = asyncio.ensure_future(ws.recv()), asyncio.ensure_future(stop.wait())
                try:
                    done, _ = await asyncio.wait({rt, st}, timeout=timeout, return_when=_FIRST)
                finally:
                    # Await both children even if done so a close racing stop consumes recv errors.
                    await _cancel_tasks(rt, st)
                if st in done or rt not in done:
                    if st not in done:
                        log.info("proactive reconnect after max session time")
                    return
                try:
                    msg = rt.result()
                except asyncio.CancelledError:
                    raise
                except Exception as exc:
                    log.warning("recv failed: %s", type(exc).__name__)
                    return
                try:
                    raw = json.loads(msg.decode() if isinstance(msg, bytes) else msg)
                except ValueError:
                    log.warning("non-json stream frame dropped")
                    continue
                if not isinstance(raw, dict):
                    continue
                if raw.get("e") == "listenKeyExpired":
                    log.warning("listenKeyExpired - rotating listen key")
                    return
                await self._on_event(StreamEvent(raw=raw, received_at=time.monotonic()))
        finally:
            await _cancel_tasks(keepalive)

    async def _keepalive_loop(self, stop: asyncio.Event) -> None:
        while not stop.is_set():
            with contextlib.suppress(TimeoutError):
                await asyncio.wait_for(stop.wait(), timeout=self._keepalive_s)
                return
            try:
                await self._client.keepalive_listen_key(self._account_id)
            except Exception as exc:
                log.warning("listenKey keepalive failed: %s", type(exc).__name__)

    async def _safe_cb(self, name: str, cb: Callable[[], Awaitable[None]] | None) -> None:
        if cb is not None:
            try:
                await cb()
            except Exception as exc:
                log.error("%s handler failed: %s", name, type(exc).__name__)
