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

from copytradeaster.domain.coercion import BoundedTTLMap

if TYPE_CHECKING:
    from copytradeaster.trading.snapshots import SnapshotPublication

_EventQueue = asyncio.Queue[dict[str, Any]]
LIVE_TICKET_TTL_S, LIVE_QUEUE_MAX = 20.0, 8
MAX_TICKETS_PER_USER, MAX_TICKETS_GLOBAL = 8, 1024
MAX_CONNECTIONS_PER_USER, MAX_CONNECTIONS_GLOBAL = 4, 64
MAX_PRE_AUTH_CONNECTIONS, SOCKET_CLOSE_TIMEOUT_S = 16, 2.0


class LiveTicketRateLimitError(RuntimeError):
    """Raised when a user or global pending-ticket budget is exhausted."""


@dataclass(frozen=True, slots=True)
class LiveGrant:
    user_id: int
    account_id: str


@dataclass(slots=True)
class _Subscription:
    user_id: int | None
    account_id: str
    queue: _EventQueue
    socket: Any | None
    connected_at: float
    closed: bool = False


class LiveTicketStore:
    """Short-lived single-use tickets; only SHA-256 digests are retained."""

    def __init__(
        self,
        *,
        ttl_s: float = LIVE_TICKET_TTL_S,
        clock: Callable[[], float] = time.monotonic,
        max_pending: int = MAX_TICKETS_GLOBAL,
        max_per_user: int = MAX_TICKETS_PER_USER,
    ) -> None:
        if min(ttl_s, max_pending, max_per_user) <= 0:
            raise ValueError("live ticket bounds must be positive")
        self.ttl_s, self._max_pending, self._max_per_user = (
            float(ttl_s),
            int(max_pending),
            int(max_per_user),
        )
        self._tickets: BoundedTTLMap[bytes, LiveGrant] = BoundedTTLMap(
            ttl_s=self.ttl_s, max_entries=self._max_pending, clock=clock
        )
        self._lock = asyncio.Lock()

    async def issue(self, grant: LiveGrant) -> str:
        token = secrets.token_urlsafe(32)
        async with self._lock:
            self._tickets.prune()
            vals = self._tickets._entries.values()
            if sum(1 for g, _ in vals if g.user_id == grant.user_id) >= self._max_per_user:
                raise LiveTicketRateLimitError("per-user pending ticket cap reached")
            if len(self._tickets) >= self._max_pending:
                raise LiveTicketRateLimitError("global pending ticket cap reached")
            self._tickets.set(hashlib.sha256(token.encode()).digest(), grant)
        return token

    async def consume(self, token: str) -> LiveGrant | None:
        if not token or len(token) > 256:
            return None
        async with self._lock:
            self._tickets.prune()
            return self._tickets.pop(hashlib.sha256(token.encode()).digest())

    async def _purge(self, pred: Callable[[LiveGrant], bool]) -> int:
        async with self._lock:
            keys = [k for k, (g, _) in tuple(self._tickets._entries.items()) if pred(g)]
            for k in keys:
                self._tickets.pop(k)
        return len(keys)

    async def purge_user(self, user_id: int) -> int:
        return await self._purge(lambda g: g.user_id == user_id)

    async def purge_account(self, account_id: str) -> int:
        return await self._purge(lambda g: g.account_id == account_id)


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
        if min(queue_max, max_per_user, max_global, max_pre_auth) <= 0:
            raise ValueError("live hub bounds must be positive")
        self._queue_max, self._max_per_user = int(queue_max), int(max_per_user)
        self._max_global, self._max_pre_auth = int(max_global), int(max_pre_auth)
        self._clock, self._on_subscriber_change = clock, on_subscriber_change
        self._queues: dict[str, set[_EventQueue]] = {}
        self._subs: dict[_EventQueue, _Subscription] = {}
        self._revisions: dict[str, int] = {}
        self._health: dict[str, str] = {}
        self._last_update_at: dict[str, str] = {}
        # Per-process epoch lets clients re-baseline revisions across restarts.
        self._pre_auth_count, self._epoch = 0, secrets.token_hex(8)

    def active_accounts(self) -> frozenset[str]:
        return frozenset(aid for aid, qs in self._queues.items() if qs)

    def has_subscribers(self, account_id: str) -> bool:
        return bool(self._queues.get(account_id))

    def try_acquire_pre_auth(self) -> bool:
        cur = self._pre_auth_count
        if cur >= self._max_pre_auth or len(self._subs) + cur >= self._max_global:
            return False
        self._pre_auth_count = cur + 1
        return True

    def release_pre_auth(self) -> None:
        self._pre_auth_count = max(0, self._pre_auth_count - 1)

    def subscribe(
        self, account_id: str, *, user_id: int | None = None, socket: Any | None = None
    ) -> tuple[_EventQueue, dict[str, Any]]:
        q: _EventQueue = asyncio.Queue(maxsize=self._queue_max)
        self._subs[q] = _Subscription(user_id, account_id, q, socket, self._clock())
        self._queues.setdefault(account_id, set()).add(q)
        self._notify(account_id)
        hello = {
            "type": "hello",
            "epoch": self._epoch,
            "revision": self._revisions.get(account_id, 0),
            "health": self._health.get(account_id, "connecting"),
            "updated_at": self._last_update_at.get(account_id),
        }
        return q, hello

    async def register_socket(
        self, user_id: int, account_id: str, socket: Any
    ) -> tuple[_EventQueue, dict[str, Any]] | None:
        subs = sorted(
            (s for s in self._subs.values() if s.user_id == user_id), key=lambda s: s.connected_at
        )
        to_evict = subs[: max(0, len(subs) - self._max_per_user + 1)]
        if len(self._subs) - len(to_evict) >= self._max_global:
            return None
        socks, affected = self._detach_many(to_evict, 4009, b"session_limit")
        q, initial = self.subscribe(account_id, user_id=user_id, socket=socket)
        await self._finish_evict(socks, affected - {account_id}, 4009, b"session_limit")
        return q, initial

    def _remove_queue(self, account_id: str, queue: _EventQueue) -> bool:
        if (sub := self._subs.pop(queue, None)) is not None:
            sub.closed = True
        if (qs := self._queues.get(account_id)) is None:
            return False
        qs.discard(queue)
        if not qs:
            self._queues.pop(account_id, None)
        return True

    def unsubscribe(self, account_id: str, queue: _EventQueue) -> None:
        if self._remove_queue(account_id, queue):
            self._notify(account_id)

    async def _finish_evict(
        self, socks: list[Any], affected: set[str], code: int, reason: bytes
    ) -> None:
        for aid in affected:
            self._notify(aid)
        coros = [
            asyncio.wait_for(s.close(code=code, message=reason), timeout=SOCKET_CLOSE_TIMEOUT_S)
            for s in socks
            if not getattr(s, "closed", False)
        ]
        if coros:
            await asyncio.gather(*coros, return_exceptions=True)

    async def _evict(self, pred: Callable[[_Subscription], bool], code: int, reason: bytes) -> int:
        if not (targets := [s for s in tuple(self._subs.values()) if pred(s)]):
            return 0
        socks, affected = self._detach_many(targets, code, reason)
        await self._finish_evict(socks, affected, code, reason)
        return len(targets)

    async def evict_user(self, user_id: int, close_code: int = 4003) -> int:
        return await self._evict(lambda s: s.user_id == user_id, close_code, b"access_revoked")

    async def evict_account(self, account_id: str, close_code: int = 4003) -> int:
        evicted = await self._evict(
            lambda s: s.account_id == account_id, close_code, b"account_disconnected"
        )
        self.drop_account(account_id)
        return evicted

    def drop_account(self, account_id: str) -> None:
        for store in (self._revisions, self._health, self._last_update_at):
            store.pop(account_id, None)
        if targets := [s for s in tuple(self._subs.values()) if s.account_id == account_id]:
            self._detach_many(targets, 4003, b"account_disconnected")
            self._notify(account_id)
        self._queues.pop(account_id, None)

    def publish_snapshot(self, pub: SnapshotPublication) -> None:
        iso = pub.published_at.isoformat()
        self._last_update_at[pub.account_id] = iso
        self._publish(
            pub.account_id,
            {
                "type": "update",
                "resources": sorted(pub.resources),
                "source": pub.source,
                "captured_at": pub.captured_at.isoformat(),
                "updated_at": iso,
            },
        )

    def publish_history(self, account_id: str) -> None:
        self._publish(account_id, {"type": "update", "resources": ["history"]})

    def publish_health(self, account_id: str, health: str) -> bool:
        if health not in {"connecting", "live", "reconnecting"}:
            raise ValueError("invalid live health")
        if self._health.get(account_id) == health:
            return False
        self._health[account_id] = health
        self._publish(account_id, {"type": "health", "health": health})
        return True

    def _publish(self, account_id: str, payload: dict[str, Any]) -> None:
        rev = self._revisions.get(account_id, 0) + 1
        self._revisions[account_id] = rev
        event = {**payload, "revision": rev, "epoch": self._epoch}
        for q in tuple(self._queues.get(account_id, ())):
            if (sub := self._subs.get(q)) is None or not sub.closed:
                self._push_latest(q, event)

    def _detach_many(
        self, targets: list[_Subscription], code: int, reason: bytes
    ) -> tuple[list[Any], set[str]]:
        socks, affected, ev = [], set(), {"type": "_evict", "code": code, "reason": reason}
        for sub in targets:
            self._remove_queue(sub.account_id, sub.queue)
            self._push_latest(sub.queue, ev)
            affected.add(sub.account_id)
            if sub.socket is not None:
                socks.append(sub.socket)
        return socks, affected

    @staticmethod
    def _push_latest(queue: _EventQueue, event: dict[str, Any]) -> None:
        if queue.full():
            while not queue.empty():
                with contextlib.suppress(asyncio.QueueEmpty):
                    queue.get_nowait()
        with contextlib.suppress(asyncio.QueueFull):
            queue.put_nowait(event)

    def _notify(self, account_id: str) -> None:
        if self._on_subscriber_change is not None:
            self._on_subscriber_change(account_id, len(self._queues.get(account_id, ())))
