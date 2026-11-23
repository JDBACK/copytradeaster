"""Account-scoped live presentation hub and bounded single-use ticket store."""

from __future__ import annotations

import asyncio
import contextlib
import hashlib
import secrets
import time
from collections.abc import Callable
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from copytradeaster.trading.snapshots import SnapshotPublication

LIVE_TICKET_TTL_S = 20.0
LIVE_QUEUE_MAX = 8
MAX_TICKETS_PER_USER = 8
MAX_TICKETS_GLOBAL = 1024
MAX_CONNECTIONS_PER_USER = 4
MAX_CONNECTIONS_GLOBAL = 64
MAX_PRE_AUTH_CONNECTIONS = 16
SOCKET_CLOSE_TIMEOUT_S = 2.0

EVICT_SENTINEL: dict[str, Any] = {"type": "_evict"}


class LiveTicketRateLimitError(RuntimeError):
    """Raised when a user or global pending-ticket budget is exhausted."""


@dataclass(frozen=True, slots=True)
class LiveGrant:
    user_id: int
    account_id: str


@dataclass(slots=True)
class _Ticket:
    grant: LiveGrant
    expires_at: float


@dataclass(slots=True)
class _Subscription:
    user_id: int | None
    account_id: str
    queue: asyncio.Queue[dict[str, Any]]
    socket: Any | None
    connected_at: float
    closed: bool = False


def _ticket_digest(token: str) -> bytes:
    return hashlib.sha256(token.encode("utf-8")).digest()


class LiveTicketStore:
    """Short-lived single-use tickets; only a SHA-256 digest is retained.

    Per-user pending caps prevent any single user from evicting other users'
    pending handshake tickets before their WebSocket upgrade completes.
    """

    def __init__(
        self,
        *,
        ttl_s: float = LIVE_TICKET_TTL_S,
        clock: Callable[[], float] = time.monotonic,
        max_pending: int = MAX_TICKETS_GLOBAL,
        max_per_user: int = MAX_TICKETS_PER_USER,
    ) -> None:
        if ttl_s <= 0 or max_pending <= 0 or max_per_user <= 0:
            raise ValueError("live ticket bounds must be positive")
        self._ttl_s = float(ttl_s)
        self._clock = clock
        self._max_pending = int(max_pending)
        self._max_per_user = int(max_per_user)
        self._tickets: dict[bytes, _Ticket] = {}
        self._lock = asyncio.Lock()

    @property
    def ttl_s(self) -> float:
        return self._ttl_s

    async def issue(self, grant: LiveGrant) -> str:
        token = secrets.token_urlsafe(32)
        digest = _ticket_digest(token)
        async with self._lock:
            self._prune()
            user_pending = sum(
                1 for ticket in self._tickets.values() if ticket.grant.user_id == grant.user_id
            )
            if user_pending >= self._max_per_user:
                raise LiveTicketRateLimitError("per-user pending ticket cap reached")
            if len(self._tickets) >= self._max_pending:
                raise LiveTicketRateLimitError("global pending ticket cap reached")
            self._tickets[digest] = _Ticket(grant, self._clock() + self._ttl_s)
        return token

    async def consume(self, token: str) -> LiveGrant | None:
        if not token or len(token) > 256:
            return None
        digest = _ticket_digest(token)
        async with self._lock:
            self._prune()
            ticket = self._tickets.pop(digest, None)
            if ticket is None or ticket.expires_at <= self._clock():
                return None
            return ticket.grant

    async def purge_user(self, user_id: int) -> int:
        removed = 0
        async with self._lock:
            for digest, ticket in tuple(self._tickets.items()):
                if ticket.grant.user_id == user_id:
                    self._tickets.pop(digest, None)
                    removed += 1
        return removed

    async def purge_account(self, account_id: str) -> int:
        removed = 0
        async with self._lock:
            for digest, ticket in tuple(self._tickets.items()):
                if ticket.grant.account_id == account_id:
                    self._tickets.pop(digest, None)
                    removed += 1
        return removed

    def _prune(self) -> None:
        now = self._clock()
        for digest, ticket in tuple(self._tickets.items()):
            if ticket.expires_at <= now:
                self._tickets.pop(digest, None)


class MiniAppLiveHub:
    """Bounded account-scoped fan-out of invalidations, never raw Aster data."""

    def __init__(
        self,
        *,
        queue_max: int = LIVE_QUEUE_MAX,
        max_per_user: int = MAX_CONNECTIONS_PER_USER,
        max_global: int = MAX_CONNECTIONS_GLOBAL,
        max_pre_auth: int = MAX_PRE_AUTH_CONNECTIONS,
        clock: Callable[[], float] = time.monotonic,
        on_subscriber_change: Callable[[str, int], None] | None = None,
    ) -> None:
        if queue_max <= 0 or max_per_user <= 0 or max_global <= 0 or max_pre_auth <= 0:
            raise ValueError("live hub bounds must be positive")
        self._queue_max = int(queue_max)
        self._max_per_user = int(max_per_user)
        self._max_global = int(max_global)
        self._max_pre_auth = int(max_pre_auth)
        self._clock = clock
        self._on_subscriber_change = on_subscriber_change
        self._queues: dict[str, set[asyncio.Queue[dict[str, Any]]]] = {}
        self._subs: dict[asyncio.Queue[dict[str, Any]], _Subscription] = {}
        self._revisions: dict[str, int] = {}
        self._health: dict[str, str] = {}
        self._last_update_at: dict[str, str] = {}
        self._pre_auth_count = 0
        # A per-process epoch makes the revision counter interpretable across a
        # backend restart: revisions restart at 0, so a client holding a higher
        # watermark from the previous process would otherwise reject every new
        # event as stale/out-of-order and latch "stale" until the counter caught
        # up. Opaque and secret-free; only used for client re-baselining.
        self._epoch = secrets.token_hex(8)

    def set_subscriber_callback(self, callback: Callable[[str, int], None] | None) -> None:
        self._on_subscriber_change = callback

    @property
    def total_connections(self) -> int:
        return len(self._subs)

    @property
    def pre_auth_connections(self) -> int:
        return self._pre_auth_count

    def active_accounts(self) -> frozenset[str]:
        return frozenset(account_id for account_id, queues in self._queues.items() if queues)

    def has_subscribers(self, account_id: str) -> bool:
        return bool(self._queues.get(account_id))

    def subscriber_count(self, account_id: str | None = None) -> int:
        if account_id is None:
            return len(self._subs)
        return len(self._queues.get(account_id, ()))

    def try_acquire_pre_auth(self) -> bool:
        if self._pre_auth_count >= self._max_pre_auth:
            return False
        if len(self._subs) + self._pre_auth_count >= self._max_global:
            return False
        self._pre_auth_count += 1
        return True

    def release_pre_auth(self) -> None:
        if self._pre_auth_count > 0:
            self._pre_auth_count -= 1

    def _hello(self, account_id: str) -> dict[str, Any]:
        return {
            "type": "hello",
            "epoch": self._epoch,
            "revision": self._revisions.get(account_id, 0),
            "health": self._health.get(account_id, "connecting"),
            "updated_at": self._last_update_at.get(account_id),
        }

    def subscribe(
        self,
        account_id: str,
        *,
        user_id: int | None = None,
        socket: Any | None = None,
    ) -> tuple[asyncio.Queue[dict[str, Any]], dict[str, Any]]:
        queue: asyncio.Queue[dict[str, Any]] = asyncio.Queue(maxsize=self._queue_max)
        sub = _Subscription(
            user_id=user_id,
            account_id=account_id,
            queue=queue,
            socket=socket,
            connected_at=self._clock(),
        )
        self._subs[queue] = sub
        self._queues.setdefault(account_id, set()).add(queue)
        self._notify_subscriber_change(account_id)
        return queue, self._hello(account_id)

    async def register_socket(
        self,
        user_id: int,
        account_id: str,
        socket: Any,
    ) -> tuple[asyncio.Queue[dict[str, Any]], dict[str, Any]] | None:
        """Register an authenticated WS socket enforcing per-user and global caps.

        When a user opens a connection beyond ``max_per_user``, their oldest
        socket(s) are evicted cleanly with close code ``4009`` (``session_limit``).
        Returns ``None`` if the global connection cap would still be exceeded.
        """
        user_subs = sorted(
            (sub for sub in self._subs.values() if sub.user_id == user_id),
            key=lambda sub: sub.connected_at,
        )
        evict_count = max(0, len(user_subs) - self._max_per_user + 1)
        to_evict = user_subs[:evict_count]
        if len(self._subs) - len(to_evict) >= self._max_global:
            return None

        evicted_sockets: list[Any] = []
        affected_accounts: set[str] = set()
        for old in to_evict:
            self._detach_subscription(old, close_code=4009, reason=b"session_limit")
            affected_accounts.add(old.account_id)
            if old.socket is not None:
                evicted_sockets.append(old.socket)

        queue, initial = self.subscribe(account_id, user_id=user_id, socket=socket)
        for changed in affected_accounts:
            if changed != account_id:
                self._notify_subscriber_change(changed)

        if evicted_sockets:
            await self._close_sockets(evicted_sockets, code=4009, message=b"session_limit")
        return queue, initial

    def unsubscribe(self, account_id: str, queue: asyncio.Queue[dict[str, Any]]) -> None:
        sub = self._subs.pop(queue, None)
        if sub is not None:
            sub.closed = True
        queues = self._queues.get(account_id)
        if queues is None:
            return
        queues.discard(queue)
        if not queues:
            self._queues.pop(account_id, None)
        self._notify_subscriber_change(account_id)

    async def evict_user(self, user_id: int, close_code: int = 4003) -> int:
        """Close and detach every active WebSocket belonging to ``user_id``."""
        targets = [sub for sub in tuple(self._subs.values()) if sub.user_id == user_id]
        return await self._evict_subscriptions(
            targets, close_code=close_code, reason=b"access_revoked"
        )

    async def evict_account(self, account_id: str, close_code: int = 4003) -> int:
        """Close every active socket for ``account_id`` and purge hub metadata."""
        targets = [sub for sub in tuple(self._subs.values()) if sub.account_id == account_id]
        evicted = await self._evict_subscriptions(
            targets, close_code=close_code, reason=b"account_disconnected"
        )
        self.drop_account(account_id)
        return evicted

    def drop_account(self, account_id: str) -> None:
        """Remove cached per-account revision/health/timestamp metadata."""
        self._revisions.pop(account_id, None)
        self._health.pop(account_id, None)
        self._last_update_at.pop(account_id, None)
        remaining = list(self._queues.pop(account_id, ()))
        evict_event = {"type": "_evict", "code": 4003, "reason": b"account_disconnected"}
        for queue in remaining:
            sub = self._subs.pop(queue, None)
            if sub is not None:
                sub.closed = True
            self._push_latest(queue, evict_event)
        if remaining:
            self._notify_subscriber_change(account_id)

    def publish_snapshot(self, publication: SnapshotPublication) -> None:
        self._last_update_at[publication.account_id] = publication.published_at.isoformat()
        self._publish(
            publication.account_id,
            {
                "type": "update",
                "resources": sorted(publication.resources),
                "source": publication.source,
                "captured_at": publication.captured_at.isoformat(),
                "updated_at": publication.published_at.isoformat(),
            },
        )

    def publish_history(self, account_id: str) -> None:
        self._publish(account_id, {"type": "update", "resources": ["history"]})

    def publish_health(self, account_id: str, health: str) -> bool:
        """Publish a changed health verdict; False when it was already current."""
        if health not in {"connecting", "live", "reconnecting"}:
            raise ValueError("invalid live health")
        if self._health.get(account_id) == health:
            return False
        self._health[account_id] = health
        self._publish(account_id, {"type": "health", "health": health})
        return True

    def _publish(self, account_id: str, payload: dict[str, Any]) -> None:
        revision = self._revisions.get(account_id, 0) + 1
        self._revisions[account_id] = revision
        event = {**payload, "revision": revision, "epoch": self._epoch}
        for queue in tuple(self._queues.get(account_id, ())):
            sub = self._subs.get(queue)
            if sub is not None and sub.closed:
                continue
            self._push_latest(queue, event)

    def _detach_subscription(
        self,
        sub: _Subscription,
        *,
        close_code: int = 4003,
        reason: bytes = b"access_revoked",
    ) -> None:
        sub.closed = True
        self._subs.pop(sub.queue, None)
        queues = self._queues.get(sub.account_id)
        if queues is not None:
            queues.discard(sub.queue)
            if not queues:
                self._queues.pop(sub.account_id, None)
        self._push_latest(sub.queue, {"type": "_evict", "code": close_code, "reason": reason})

    async def _evict_subscriptions(
        self,
        targets: list[_Subscription],
        *,
        close_code: int,
        reason: bytes,
    ) -> int:
        if not targets:
            return 0
        affected_accounts: set[str] = set()
        sockets: list[Any] = []
        for sub in targets:
            self._detach_subscription(sub, close_code=close_code, reason=reason)
            affected_accounts.add(sub.account_id)
            if sub.socket is not None:
                sockets.append(sub.socket)
        for account_id in affected_accounts:
            self._notify_subscriber_change(account_id)
        if sockets:
            await self._close_sockets(sockets, code=close_code, message=reason)
        return len(targets)

    @staticmethod
    async def _close_sockets(sockets: list[Any], *, code: int, message: bytes) -> None:
        async def _close_one(sock: Any) -> None:
            if getattr(sock, "closed", False):
                return
            with contextlib.suppress(Exception):
                await asyncio.wait_for(
                    sock.close(code=code, message=message),
                    timeout=SOCKET_CLOSE_TIMEOUT_S,
                )

        await asyncio.gather(*(_close_one(sock) for sock in sockets), return_exceptions=True)

    @staticmethod
    def _push_latest(queue: asyncio.Queue[dict[str, Any]], event: dict[str, Any]) -> None:
        if queue.full():
            while not queue.empty():
                with contextlib.suppress(asyncio.QueueEmpty):
                    queue.get_nowait()
        with contextlib.suppress(asyncio.QueueFull):
            queue.put_nowait(event)

    def _notify_subscriber_change(self, account_id: str) -> None:
        if self._on_subscriber_change is not None:
            self._on_subscriber_change(account_id, len(self._queues.get(account_id, ())))


__all__ = [
    "EVICT_SENTINEL",
    "LIVE_QUEUE_MAX",
    "LIVE_TICKET_TTL_S",
    "MAX_CONNECTIONS_GLOBAL",
    "MAX_CONNECTIONS_PER_USER",
    "MAX_PRE_AUTH_CONNECTIONS",
    "MAX_TICKETS_GLOBAL",
    "MAX_TICKETS_PER_USER",
    "LiveGrant",
    "LiveTicketRateLimitError",
    "LiveTicketStore",
    "MiniAppLiveHub",
    "_ticket_digest",
]
