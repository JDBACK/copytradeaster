"""Live presentation supervisor over follower snapshots and Aster stream hints."""

from __future__ import annotations

import asyncio
import contextlib
import time
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from decimal import Decimal
from typing import TYPE_CHECKING, Any

from websockets.asyncio.client import connect as default_ws_factory

from copytradeaster.aster.user_stream import StreamEvent, UserStream
from copytradeaster.logging_utils import get_logger
from copytradeaster.miniapp.live_hub import (
    EVICT_SENTINEL,
    LIVE_QUEUE_MAX,
    LIVE_TICKET_TTL_S,
    MAX_CONNECTIONS_GLOBAL,
    MAX_CONNECTIONS_PER_USER,
    MAX_PRE_AUTH_CONNECTIONS,
    MAX_TICKETS_GLOBAL,
    MAX_TICKETS_PER_USER,
    LiveGrant,
    LiveTicketRateLimitError,
    LiveTicketStore,
    MiniAppLiveHub,
    _ticket_digest,
)
from copytradeaster.miniapp.live_quotes import (
    LIVE_MARK_ACK_TIMEOUT_S,
    MARK_FALLBACK_FRESH_S,
    MARK_FALLBACK_INTERVAL_S,
    MARK_FRAME_FRESH_S,
    MARK_RENDER_CADENCE_S,
    MARKET_BACKOFF_INITIAL_S,
    MARKET_BACKOFF_MAX_S,
    MarkPriceCoordinator,
    MarkQuoteTimings,
    _fresh,
    _mark_prices,
)
from copytradeaster.storage.repositories import TelegramUserRepo
from copytradeaster.trading.coordinator import FollowerRuntime

if TYPE_CHECKING:
    from copytradeaster.app import App

log = get_logger(__name__)

FOLLOWER_SYNC_INTERVAL_S = 1.0
FOLLOWER_EVENT_DEBOUNCE_S = 0.2
FOLLOWER_IDLE_DETACH_TTL_S = 60.0
FOLLOWER_EVENT_TYPES = frozenset(
    {"ACCOUNT_UPDATE", "ORDER_TRADE_UPDATE", "ACCOUNT_CONFIG_UPDATE", "MARGIN_CALL"}
)


@dataclass(slots=True)
class _FollowerHandle:
    runtime: FollowerRuntime
    stop: asyncio.Event
    task: asyncio.Task[None]


class MiniAppLiveRuntime:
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
        self.app = app
        self._clock = clock
        self._follower_idle_ttl_s = float(follower_idle_ttl_s)
        self._wake_supervisor = asyncio.Event()
        self.hub = MiniAppLiveHub(on_subscriber_change=self._on_subscriber_change)
        self.tickets = LiveTicketStore()
        self._users = TelegramUserRepo(app.db)
        self._user_stream_factory = user_stream_factory
        self._market_ws_factory = market_ws_factory
        self._stop = asyncio.Event()
        self._supervisor_task: asyncio.Task[None] | None = None
        self._market_task: asyncio.Task[None] | None = None
        self._fallback_task: asyncio.Task[None] | None = None
        self._followers: dict[str, _FollowerHandle] = {}
        self._idle_since: dict[str, float] = {}
        self._private_health: dict[str, bool] = {}
        self._quotes = MarkPriceCoordinator(timings=self._quote_timings)
        self._unsubscribe = app.follower_snapshots.subscribe(self.hub.publish_snapshot)

    def _ensure_quotes(self) -> MarkPriceCoordinator:
        quotes = self.__dict__.get("_quotes")
        if quotes is None:
            quotes = MarkPriceCoordinator(timings=self._quote_timings)
            self.__dict__["_quotes"] = quotes
        return quotes

    @staticmethod
    def _quote_timings() -> MarkQuoteTimings:
        return MarkQuoteTimings(
            ack_timeout_s=LIVE_MARK_ACK_TIMEOUT_S,
            backoff_initial_s=MARKET_BACKOFF_INITIAL_S,
            backoff_max_s=MARKET_BACKOFF_MAX_S,
            fallback_interval_s=MARK_FALLBACK_INTERVAL_S,
            fallback_fresh_s=MARK_FALLBACK_FRESH_S,
            frame_fresh_s=MARK_FRAME_FRESH_S,
            render_cadence_s=MARK_RENDER_CADENCE_S,
        )

    @property
    def _market_frames(self) -> dict[str, float]:
        return self._ensure_quotes().market_frames

    @_market_frames.setter
    def _market_frames(self, value: dict[str, float]) -> None:
        self._ensure_quotes().market_frames = value

    @property
    def _fallback_quotes_at(self) -> dict[str, float]:
        return self._ensure_quotes().fallback_quotes_at

    @_fallback_quotes_at.setter
    def _fallback_quotes_at(self, value: dict[str, float]) -> None:
        self._ensure_quotes().fallback_quotes_at = value

    @property
    def _pending_marks(self) -> dict[str, Decimal]:
        return self._ensure_quotes().pending_marks

    @_pending_marks.setter
    def _pending_marks(self, value: dict[str, Decimal]) -> None:
        self._ensure_quotes().pending_marks = value

    @property
    def _marks_flushed_at(self) -> float:
        return self._ensure_quotes().marks_flushed_at

    @_marks_flushed_at.setter
    def _marks_flushed_at(self, value: float) -> None:
        self._ensure_quotes().marks_flushed_at = value

    @property
    def _quotes_live(self) -> bool:
        return self._ensure_quotes().quotes_live

    @_quotes_live.setter
    def _quotes_live(self, value: bool) -> None:
        self._ensure_quotes().quotes_live = value

    async def start(self) -> None:
        if self._supervisor_task is not None:
            return
        self._stop.clear()
        self._supervisor_task = asyncio.create_task(
            self._supervise_followers(), name="miniapp-follower-streams"
        )
        self._market_task = asyncio.create_task(
            self._run_market_stream(), name="miniapp-mark-price-stream"
        )
        self._fallback_task = asyncio.create_task(
            self._run_mark_fallback(), name="miniapp-mark-price-fallback"
        )

    async def stop(self) -> None:
        self._stop.set()
        self._wake_supervisor.set()
        self._ensure_quotes().cancel_flush_timer()
        tasks = [
            task
            for task in (self._supervisor_task, self._market_task, self._fallback_task)
            if task is not None
        ]
        self._supervisor_task = None
        self._market_task = None
        self._fallback_task = None
        for task in tasks:
            task.cancel()
        if tasks:
            await asyncio.gather(*tasks, return_exceptions=True)
        for account_id in tuple(self._followers):
            await self._stop_follower(account_id, drop_hub=True)
        self._ensure_quotes().cancel_flush_timer()
        self._unsubscribe()

    async def issue_ticket(self, user_id: int) -> dict[str, Any] | None:
        # access_enabled is the sole interactive auth boundary (never blocked_at).
        row = await self._users.get(user_id)
        if row is None or not int(row["access_enabled"]) or row["account_id"] is None:
            return None
        account_id = str(row["account_id"])
        if self.app.follower_registry.get(account_id) is None:
            return None
        token = await self.tickets.issue(LiveGrant(int(user_id), account_id))
        return {"ticket": token, "expires_in": int(self.tickets.ttl_s)}

    async def consume_ticket(self, token: str) -> LiveGrant | None:
        grant = await self.tickets.consume(token)
        if grant is None:
            return None
        row = await self._users.get(grant.user_id)
        if (
            row is None
            or not int(row["access_enabled"])
            or str(row["account_id"] or "") != grant.account_id
            or self.app.follower_registry.get(grant.account_id) is None
        ):
            return None
        return grant

    async def evict_user(self, user_id: int, close_code: int = 4003) -> int:
        """Close active sockets and purge pending tickets for a revoked user."""
        await self.tickets.purge_user(user_id)
        return await self.hub.evict_user(user_id, close_code=close_code)

    async def evict_account(self, account_id: str, close_code: int = 4003) -> int:
        """Close active sockets, purge pending tickets and stop streams for an account."""
        await self.tickets.purge_account(account_id)
        evicted = await self.hub.evict_account(account_id, close_code=close_code)
        await self._stop_follower(account_id, drop_hub=True)
        return evicted

    def publish_history(self, account_id: str) -> None:
        self.hub.publish_history(account_id)

    def _on_subscriber_change(self, account_id: str, count: int) -> None:
        if count > 0:
            self._idle_since.pop(account_id, None)
            runtime = self.app.follower_registry.get(account_id)
            if runtime is not None and getattr(runtime, "execution_mode", "REAL") != "REAL":
                self._private_health[account_id] = True
                self._publish_health(account_id)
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
                stop_wait = asyncio.create_task(self._stop.wait())
                wake_wait = asyncio.create_task(self._wake_supervisor.wait())
                try:
                    await asyncio.wait(
                        {stop_wait, wake_wait},
                        timeout=FOLLOWER_SYNC_INTERVAL_S,
                        return_when=asyncio.FIRST_COMPLETED,
                    )
                finally:
                    for task in (stop_wait, wake_wait):
                        if not task.done():
                            task.cancel()
                    await asyncio.gather(stop_wait, wake_wait, return_exceptions=True)
        finally:
            for account_id in tuple(self._followers):
                await self._stop_follower(account_id, drop_hub=True)

    async def _sync_followers_once(self) -> None:
        now = self._clock()
        registry_by_id = {
            runtime.account_id: runtime for runtime in self.app.follower_registry.snapshot()
        }
        active_accounts = self.hub.active_accounts()

        # 1. Evict removed accounts (`4003`), restart replaced/mode-changed streams
        #    without closing active WS sessions, and detach streams past idle TTL.
        for account_id, handle in tuple(self._followers.items()):
            current = registry_by_id.get(account_id)
            if current is None:
                await self.evict_account(account_id, close_code=4003)
                continue
            if (
                current is not handle.runtime
                or getattr(current, "execution_mode", "REAL") != "REAL"
            ):
                await self._stop_follower(account_id, drop_hub=False)
                continue
            if account_id in active_accounts:
                self._idle_since.pop(account_id, None)
                continue
            idle_started = self._idle_since.setdefault(account_id, now)
            if now - idle_started >= self._follower_idle_ttl_s:
                await self._stop_follower(account_id, drop_hub=False)

        # 2. Attach on-demand streams (REAL) or mark live health (SHADOW) for subscribed accounts.
        for account_id in active_accounts:
            runtime = registry_by_id.get(account_id)
            if runtime is None:
                await self.evict_account(account_id, close_code=4003)
                continue
            if getattr(runtime, "execution_mode", "REAL") == "REAL":
                if account_id not in self._followers:
                    self._start_follower(runtime)
            else:
                self._private_health[account_id] = True
                self._publish_health(account_id)

        # 3. Clean stale SHADOW private health entries once unsubscribed or removed.
        for account_id in tuple(self._private_health):
            if account_id not in self._followers and account_id not in active_accounts:
                self._private_health.pop(account_id, None)

    def _start_follower(self, runtime: FollowerRuntime) -> None:
        stop = asyncio.Event()
        task = asyncio.create_task(
            self._run_follower(runtime, stop),
            name=f"miniapp-follower-stream:{runtime.account_id}",
        )
        self._followers[runtime.account_id] = _FollowerHandle(runtime, stop, task)
        self._idle_since.pop(runtime.account_id, None)
        self._private_health[runtime.account_id] = False
        self._publish_health(runtime.account_id)

    async def _stop_follower(self, account_id: str, *, drop_hub: bool = True) -> None:
        handle = self._followers.pop(account_id, None)
        self._idle_since.pop(account_id, None)
        self._private_health.pop(account_id, None)
        if drop_hub:
            self.hub.drop_account(account_id)
        if handle is None:
            return
        handle.stop.set()
        handle.task.cancel()
        with contextlib.suppress(asyncio.CancelledError, Exception):
            await handle.task
        close_key = getattr(handle.runtime.client, "close_listen_key", None)
        if callable(close_key):
            with contextlib.suppress(Exception):
                await close_key(account_id)

    async def _run_follower(self, runtime: FollowerRuntime, stop: asyncio.Event) -> None:
        dirty = asyncio.Event()
        refresh_lock = asyncio.Lock()
        stream_state = {"socket_live": False}

        async def refresh(*, connected_boundary: bool = False) -> None:
            async with refresh_lock:
                if self.app.follower_registry.get(runtime.account_id) is not runtime:
                    return
                try:
                    await self.app.coordinator.snapshot_follower(runtime)
                except Exception as exc:
                    self._private_health[runtime.account_id] = False
                    self._publish_health(runtime.account_id)
                    log.warning(
                        "follower live snapshot failed account_id=%s class=%s",
                        runtime.account_id,
                        type(exc).__name__,
                    )
                    if connected_boundary:
                        raise
                    return
                self._private_health[runtime.account_id] = stream_state["socket_live"]
                self._publish_health(runtime.account_id)

        async def on_event(event: StreamEvent) -> None:
            if str(event.raw.get("e") or "") in FOLLOWER_EVENT_TYPES:
                dirty.set()

        async def on_reconnect() -> None:
            stream_state["socket_live"] = False
            self._private_health[runtime.account_id] = False
            self._publish_health(runtime.account_id)

        async def on_connected() -> None:
            stream_state["socket_live"] = True
            await refresh(connected_boundary=True)

        async def on_disconnected() -> None:
            stream_state["socket_live"] = False
            self._private_health[runtime.account_id] = False
            self._publish_health(runtime.account_id)

        async def refresh_worker() -> None:
            while not stop.is_set():
                dirty_wait = asyncio.create_task(dirty.wait())
                stop_wait = asyncio.create_task(stop.wait())
                try:
                    done, _ = await asyncio.wait(
                        {dirty_wait, stop_wait}, return_when=asyncio.FIRST_COMPLETED
                    )
                finally:
                    for task in (dirty_wait, stop_wait):
                        if not task.done():
                            task.cancel()
                    await asyncio.gather(dirty_wait, stop_wait, return_exceptions=True)
                if stop_wait in done:
                    return
                dirty.clear()
                try:
                    await asyncio.wait_for(stop.wait(), timeout=FOLLOWER_EVENT_DEBOUNCE_S)
                    return
                except TimeoutError:
                    pass
                dirty.clear()
                await refresh()

        stream = self._user_stream_factory(
            client=runtime.client,
            account_id=runtime.account_id,
            ws_base=self.app.cfg.ws_user_base,
            keepalive_min=self.app.cfg.listenkey_keepalive_min,
            on_event=on_event,
            on_reconnect=on_reconnect,
            on_connected=on_connected,
            on_disconnected=on_disconnected,
        )
        stream_task = asyncio.create_task(stream.run(stop))
        refresh_task = asyncio.create_task(refresh_worker())
        try:
            done, pending = await asyncio.wait(
                {stream_task, refresh_task},
                return_when=asyncio.FIRST_COMPLETED,
            )
            for task in pending:
                task.cancel()
            await asyncio.gather(*pending, return_exceptions=True)
            for task in done:
                if not task.cancelled():
                    exc = task.exception()
                    if exc is not None:
                        raise exc
        finally:
            for task in (stream_task, refresh_task):
                if not task.done():
                    task.cancel()
            await asyncio.gather(stream_task, refresh_task, return_exceptions=True)

    def _quote_symbols(self) -> list[str]:
        """Configured symbols plus any active master/follower dynamic position symbols."""
        symbols: list[str] = []
        seen: set[str] = set()

        def _add(raw: object) -> None:
            sym = str(raw or "").strip().upper()
            if sym and sym != "*" and sym not in seen:
                seen.add(sym)
                symbols.append(sym)

        for raw in getattr(getattr(self.app, "cfg", None), "symbol_whitelist", ()) or ():
            _add(raw)
        master_state = getattr(getattr(self.app, "projector", None), "state", None)
        master_positions = getattr(master_state, "positions", None) or {}
        for key, pos in master_positions.items():
            if getattr(pos, "qty", 0) != 0:
                _add(getattr(key, "symbol", None))
        snapshots = getattr(self.app, "follower_snapshots", None)
        active_fn = getattr(snapshots, "active_symbols", None)
        if callable(active_fn):
            for sym in sorted(active_fn()):
                _add(sym)
        return symbols

    async def _run_market_stream(self) -> None:
        await self._ensure_quotes().run_market_stream(
            ws_user_base=self.app.cfg.ws_user_base,
            whitelist_fn=self._quote_symbols,
            stop=self._stop,
            ws_factory=self._market_ws_factory,
            apply_fn=self.app.follower_snapshots.apply_mark_prices,
            on_health_change=self._publish_all_health,
        )

    async def _run_mark_fallback(self) -> None:
        await self._ensure_quotes().run_mark_fallback(
            whitelist_fn=self._quote_symbols,
            stop=self._stop,
            fetch_fn=self._fetch_mark_prices,
            apply_fn=self.app.follower_snapshots.apply_mark_prices,
            on_health_change=self._publish_all_health,
        )

    async def _fetch_mark_prices(self, symbols: Sequence[str]) -> dict[str, Decimal]:
        client = getattr(self.app, "master_client", None)
        fetch = getattr(client, "mark_prices", None)
        if fetch is None:
            return {}
        return await fetch(list(symbols))

    def _record_market_frames(
        self, prices: Mapping[str, Decimal], *, at: float | None = None
    ) -> None:
        self._ensure_quotes().record_market_frames(prices, at=at)

    def _queue_mark_prices(self, prices: Mapping[str, Decimal], *, at: float | None = None) -> None:
        self._ensure_quotes().queue_mark_prices(
            prices, apply_fn=self.app.follower_snapshots.apply_mark_prices, at=at
        )

    def _flush_mark_prices(self, *, at: float | None = None) -> None:
        self._ensure_quotes().flush_mark_prices(
            apply_fn=self.app.follower_snapshots.apply_mark_prices, at=at
        )

    def _record_fallback_quotes(
        self, prices: Mapping[str, Decimal], *, at: float | None = None
    ) -> None:
        self._ensure_quotes().record_fallback_quotes(prices, at=at)

    def _needs_fallback_symbols(self, *, at: float | None = None) -> list[str]:
        return self._ensure_quotes().needs_fallback_symbols(self._quote_symbols(), at=at)

    def _unhealthy_quote_symbols(self, *, at: float | None = None) -> list[str]:
        return self._ensure_quotes().unhealthy_quote_symbols(self._quote_symbols(), at=at)

    def _silent_symbols(self, *, at: float | None = None) -> list[str]:
        return self._unhealthy_quote_symbols(at=at)

    def _refresh_health(self) -> None:
        self._ensure_quotes().refresh_health(
            self._quote_symbols(), on_change=self._publish_all_health
        )

    def _publish_all_health(self) -> None:
        for account_id in tuple(self._private_health):
            self._publish_health(account_id)

    def _publish_health(self, account_id: str) -> None:
        health = (
            "live" if self._private_health.get(account_id) and self._quotes_live else "reconnecting"
        )
        if self.hub.publish_health(account_id, health) and health != "live":
            log.info(
                "live health dropped account_id=%s private=%s quotes=%s",
                account_id,
                self._private_health.get(account_id),
                self._quotes_live,
            )


__all__ = [
    "EVICT_SENTINEL",
    "FOLLOWER_IDLE_DETACH_TTL_S",
    "LIVE_MARK_ACK_TIMEOUT_S",
    "LIVE_QUEUE_MAX",
    "LIVE_TICKET_TTL_S",
    "MARK_FALLBACK_FRESH_S",
    "MARK_FALLBACK_INTERVAL_S",
    "MARK_FRAME_FRESH_S",
    "MARK_RENDER_CADENCE_S",
    "MARKET_BACKOFF_INITIAL_S",
    "MARKET_BACKOFF_MAX_S",
    "MAX_CONNECTIONS_GLOBAL",
    "MAX_CONNECTIONS_PER_USER",
    "MAX_PRE_AUTH_CONNECTIONS",
    "MAX_TICKETS_GLOBAL",
    "MAX_TICKETS_PER_USER",
    "LiveGrant",
    "LiveTicketRateLimitError",
    "LiveTicketStore",
    "MarkPriceCoordinator",
    "MarkQuoteTimings",
    "MiniAppLiveHub",
    "MiniAppLiveRuntime",
    "_fresh",
    "_mark_prices",
    "_ticket_digest",
]
