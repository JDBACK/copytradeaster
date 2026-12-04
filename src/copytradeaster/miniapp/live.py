"""Live presentation supervisor over follower snapshots and Aster stream hints."""

from __future__ import annotations

import asyncio
import contextlib
import time
from collections.abc import Callable
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any

from websockets.asyncio.client import connect as default_ws_factory

from copytradeaster.aster.user_stream import StreamEvent, UserStream
from copytradeaster.logging_utils import get_logger
from copytradeaster.miniapp import live_hub as _hub
from copytradeaster.miniapp import live_quotes as _q
from copytradeaster.storage.repositories import TelegramUserRepo

if TYPE_CHECKING:
    from copytradeaster.app import App
    from copytradeaster.trading.coordinator import FollowerRuntime

log = get_logger(__name__)
LiveGrant, LiveTicketRateLimitError = _hub.LiveGrant, _hub.LiveTicketRateLimitError
LiveTicketStore, MiniAppLiveHub = _hub.LiveTicketStore, _hub.MiniAppLiveHub
_mark_prices, LIVE_MARK_ACK_TIMEOUT_S = _q._mark_prices, _q.LIVE_MARK_ACK_TIMEOUT_S
MARK_FALLBACK_FRESH_S = _q.MARK_FALLBACK_FRESH_S
MARK_FALLBACK_INTERVAL_S = _q.MARK_FALLBACK_INTERVAL_S
MARK_FRAME_FRESH_S, MARK_RENDER_CADENCE_S = _q.MARK_FRAME_FRESH_S, _q.MARK_RENDER_CADENCE_S
MARKET_BACKOFF_INITIAL_S = _q.MARKET_BACKOFF_INITIAL_S
MARKET_BACKOFF_MAX_S = _q.MARKET_BACKOFF_MAX_S
FOLLOWER_SYNC_INTERVAL_S, FOLLOWER_EVENT_DEBOUNCE_S, FOLLOWER_IDLE_DETACH_TTL_S = 1.0, 0.2, 60.0
FOLLOWER_EVENT_TYPES = frozenset(
    {"ACCOUNT_UPDATE", "ORDER_TRADE_UPDATE", "ACCOUNT_CONFIG_UPDATE", "MARGIN_CALL"}
)


@dataclass(slots=True)
class _FollowerHandle:
    runtime: FollowerRuntime
    stop: asyncio.Event
    task: asyncio.Task[None]


def _is_real(rt: Any) -> bool:
    return getattr(rt, "execution_mode", "REAL") == "REAL"


async def _wait_events(*events: asyncio.Event, timeout: float | None = None) -> set[asyncio.Event]:
    tasks = {asyncio.create_task(ev.wait()): ev for ev in events}
    try:
        done, _ = await asyncio.wait(tasks, timeout=timeout, return_when=asyncio.FIRST_COMPLETED)
    finally:
        await _q.cancel_tasks(tuple(tasks))
    return {tasks[t] for t in done}


class MiniAppLiveRuntime(_q.MarkQuoteMixin):
    """Own on-demand follower private streams, shared mark stream, tickets and fan-out."""

    def __init__(
        self,
        app: App,
        *,
        user_stream_factory: Callable[..., UserStream] = UserStream,
        market_ws_factory: Callable[[str], Any] = default_ws_factory,
        follower_idle_ttl_s: float = FOLLOWER_IDLE_DETACH_TTL_S,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        if follower_idle_ttl_s < 0:
            raise ValueError("follower_idle_ttl_s must be non-negative")
        self.app, self._clock, self._follower_idle_ttl_s = app, clock, float(follower_idle_ttl_s)
        self._wake_supervisor, self._stop = asyncio.Event(), asyncio.Event()
        self.hub = MiniAppLiveHub(on_subscriber_change=self._on_subscriber_change)
        self.tickets, self._users = LiveTicketStore(), TelegramUserRepo(app.db)
        self._user_stream_factory, self._market_ws_factory = user_stream_factory, market_ws_factory
        self._tasks: tuple[asyncio.Task[None], ...] = ()
        self._followers: dict[str, _FollowerHandle] = {}
        self._idle_since: dict[str, float] = {}
        self._private_health: dict[str, bool] = {}
        self._init_quote_state()
        self._unsubscribe = app.follower_snapshots.subscribe(self.hub.publish_snapshot)

    async def start(self) -> None:
        if self._tasks:
            return
        self._stop.clear()
        specs = (
            ("miniapp-follower-streams", self._supervise_followers),
            ("miniapp-mark-price-stream", self._run_market_stream),
            ("miniapp-mark-price-fallback", self._run_mark_fallback),
        )
        self._tasks = tuple(asyncio.create_task(fn(), name=name) for name, fn in specs)

    async def stop(self) -> None:
        self._stop.set()
        self._wake_supervisor.set()
        self.cancel_flush_timer()
        tasks, self._tasks = self._tasks, ()
        await _q.cancel_tasks(tasks)
        for aid in tuple(self._followers):
            await self._stop_follower(aid, drop_hub=True)
        self.cancel_flush_timer()
        self._unsubscribe()

    async def _authorized_account(self, user_id: int, expected: str | None = None) -> str | None:
        # access_enabled is the sole interactive auth boundary (never blocked_at).
        row = await self._users.get(user_id)
        if row is None or not int(row["access_enabled"]) or row["account_id"] is None:
            return None
        aid = str(row["account_id"])
        if (expected is not None and aid != expected) or not self.app.follower_registry.get(aid):
            return None
        return aid

    async def issue_ticket(self, user_id: int) -> dict[str, Any] | None:
        if (aid := await self._authorized_account(user_id)) is None:
            return None
        tok = await self.tickets.issue(LiveGrant(int(user_id), aid))
        return {"ticket": tok, "expires_in": int(self.tickets.ttl_s)}

    async def consume_ticket(self, token: str) -> LiveGrant | None:
        if (g := await self.tickets.consume(token)) is None:
            return None
        return g if await self._authorized_account(g.user_id, g.account_id) else None

    async def evict_user(self, user_id: int, close_code: int = 4003) -> int:
        await self.tickets.purge_user(user_id)
        return await self.hub.evict_user(user_id, close_code=close_code)

    async def evict_account(self, account_id: str, close_code: int = 4003) -> int:
        await self.tickets.purge_account(account_id)
        evicted = await self.hub.evict_account(account_id, close_code=close_code)
        await self._stop_follower(account_id, drop_hub=True)
        return evicted

    def publish_history(self, account_id: str) -> None:
        self.hub.publish_history(account_id)

    def _set_private_health(self, account_id: str, live: bool) -> None:
        self._private_health[account_id] = live
        self._publish_health(account_id)

    def _on_subscriber_change(self, account_id: str, count: int) -> None:
        if count > 0:
            self._idle_since.pop(account_id, None)
            if (rt := self.app.follower_registry.get(account_id)) is not None and not _is_real(rt):
                self._set_private_health(account_id, True)
            self._wake_supervisor.set()
        elif account_id in self._followers:
            self._idle_since.setdefault(account_id, self._clock())
        else:
            self._private_health.pop(account_id, None)

    async def _supervise_followers(self) -> None:
        try:
            while not self._stop.is_set():
                await self._sync_followers_once()
                self._wake_supervisor.clear()
                await _wait_events(
                    self._stop, self._wake_supervisor, timeout=FOLLOWER_SYNC_INTERVAL_S
                )
        finally:
            for aid in tuple(self._followers):
                await self._stop_follower(aid, drop_hub=True)

    async def _sync_followers_once(self) -> None:
        now, active = self._clock(), self.hub.active_accounts()
        reg = {rt.account_id: rt for rt in self.app.follower_registry.snapshot()}
        for aid, h in tuple(self._followers.items()):
            cur = reg.get(aid)
            if cur is None:
                await self.evict_account(aid, close_code=4003)
            elif cur is not h.runtime or not _is_real(cur):
                await self._stop_follower(aid, drop_hub=False)
            elif aid in active:
                self._idle_since.pop(aid, None)
            elif now - self._idle_since.setdefault(aid, now) >= self._follower_idle_ttl_s:
                await self._stop_follower(aid, drop_hub=False)
        for aid in active:
            if (rt := reg.get(aid)) is None:
                await self.evict_account(aid, close_code=4003)
            elif not _is_real(rt):
                self._set_private_health(aid, True)
            elif aid not in self._followers:
                stop = asyncio.Event()
                t = asyncio.create_task(
                    self._run_follower(rt, stop), name=f"miniapp-follower-stream:{aid}"
                )
                self._followers[aid] = _FollowerHandle(rt, stop, t)
                self._idle_since.pop(aid, None)
                self._set_private_health(aid, False)
        for aid in tuple(self._private_health):
            if aid not in self._followers and aid not in active:
                self._private_health.pop(aid, None)

    async def _stop_follower(self, account_id: str, *, drop_hub: bool = True) -> None:
        handle = self._followers.pop(account_id, None)
        self._idle_since.pop(account_id, None)
        self._private_health.pop(account_id, None)
        if drop_hub:
            self.hub.drop_account(account_id)
        if handle is None:
            return
        handle.stop.set()
        await _q.cancel_tasks((handle.task,))
        if callable(close_key := getattr(handle.runtime.client, "close_listen_key", None)):
            with contextlib.suppress(Exception):
                await close_key(account_id)

    async def _run_follower(self, runtime: FollowerRuntime, stop: asyncio.Event) -> None:
        aid, dirty, lock, live_sock = runtime.account_id, asyncio.Event(), asyncio.Lock(), False

        async def refresh(*, boundary: bool = False) -> None:
            async with lock:
                if self.app.follower_registry.get(aid) is not runtime:
                    return
                try:
                    await self.app.coordinator.snapshot_follower(runtime)
                except Exception as exc:
                    self._set_private_health(aid, False)
                    log.warning(
                        "follower live snapshot failed account_id=%s class=%s",
                        aid,
                        type(exc).__name__,
                    )
                    if boundary:
                        raise
                    return
                self._set_private_health(aid, live_sock)

        async def on_event(ev: StreamEvent) -> None:
            if str(ev.raw.get("e") or "") in FOLLOWER_EVENT_TYPES:
                dirty.set()

        async def on_connected() -> None:
            nonlocal live_sock
            live_sock = True
            await refresh(boundary=True)

        async def on_lost() -> None:
            nonlocal live_sock
            live_sock = False
            self._set_private_health(aid, False)

        async def refresh_worker() -> None:
            while not stop.is_set() and stop not in await _wait_events(dirty, stop):
                dirty.clear()
                if await _q._sleep_or_stop(stop, FOLLOWER_EVENT_DEBOUNCE_S):
                    return
                dirty.clear()
                await refresh()

        cfg = self.app.cfg
        stream = self._user_stream_factory(
            client=runtime.client,
            account_id=aid,
            ws_base=cfg.ws_user_base,
            keepalive_min=cfg.listenkey_keepalive_min,
            on_event=on_event,
            on_reconnect=on_lost,
            on_connected=on_connected,
            on_disconnected=on_lost,
        )
        st, rt = asyncio.create_task(stream.run(stop)), asyncio.create_task(refresh_worker())
        try:
            done, pending = await asyncio.wait({st, rt}, return_when=asyncio.FIRST_COMPLETED)
            await _q.cancel_tasks(tuple(pending))
            for task in done:
                if not task.cancelled() and (exc := task.exception()) is not None:
                    raise exc
        finally:
            await _q.cancel_tasks((st, rt))

    def _publish_all_health(self) -> None:
        for aid in tuple(self._private_health):
            self._publish_health(aid)

    def _publish_health(self, account_id: str) -> None:
        priv = self._private_health.get(account_id)
        health = "live" if priv and self._quotes_live else "reconnecting"
        if self.hub.publish_health(account_id, health) and health != "live":
            log.info(
                "live health dropped account_id=%s private=%s quotes=%s",
                account_id,
                priv,
                self._quotes_live,
            )
