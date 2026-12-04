"""Bounded process-local menu session store and view value objects."""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator, Callable
from contextlib import asynccontextmanager
from dataclasses import dataclass
from datetime import UTC, datetime

from aiogram.types import InlineKeyboardMarkup

from copytradeaster.domain.coercion import BoundedTTLMap, as_utc_datetime
from copytradeaster.telegram.menu.callbacks import Screen

DEFAULT_MAX_MENU_SESSIONS = 512
DEFAULT_MENU_SESSION_TTL_S = 24 * 3600.0
_SessionKey = tuple[int, int, int]


@dataclass(frozen=True, slots=True)
class MenuView:
    screen: Screen
    text: str
    markup: InlineKeyboardMarkup
    revision: int

    def __post_init__(self) -> None:
        # Telegram rejects messages over 4096 UTF-16/plain chars.
        if len(self.text) > 4096:
            object.__setattr__(self, "text", f"{self.text[:4093]}…")


@dataclass(frozen=True, slots=True)
class MenuSession:
    user_id: int
    chat_id: int
    message_id: int
    screen: Screen
    revision: int
    updated_at: datetime


class MenuSessionStore:
    """Bounded LRU + TTL revision and per-anchor serialization store."""

    def __init__(
        self,
        *,
        max_entries: int = DEFAULT_MAX_MENU_SESSIONS,
        ttl_seconds: float = DEFAULT_MENU_SESSION_TTL_S,
        clock: Callable[[], datetime] = lambda: datetime.now(UTC),
    ) -> None:
        if max_entries <= 0 or ttl_seconds <= 0:
            raise ValueError("menu session bounds must be positive")
        self._ttl_s, self._clock = float(ttl_seconds), clock
        self._store: BoundedTTLMap[_SessionKey, MenuSession] = BoundedTTLMap(
            ttl_s=self._ttl_s, max_entries=int(max_entries), clock=self._now
        )
        self._sessions = self._store._entries
        self._locks: dict[_SessionKey, asyncio.Lock] = {}
        self._guard = asyncio.Lock()

    def _now(self) -> float:
        return self._clock().timestamp()

    def _drop_idle(self, key: _SessionKey) -> None:
        if (lock := self._locks.get(key)) is not None and not lock.locked():
            self._locks.pop(key, None)

    def _prune(self, now: float | None = None) -> None:
        self._store.prune(self._now() if now is None else now)
        for key in tuple(self._locks):
            if key not in self._sessions:
                self._drop_idle(key)

    @asynccontextmanager
    async def serialized(self, user_id: int, chat_id: int, message_id: int) -> AsyncIterator[None]:
        key = (user_id, chat_id, message_id)
        async with self._guard:
            self._prune()
            lock = self._locks.setdefault(key, asyncio.Lock())
        try:
            async with lock:
                yield
        finally:
            async with self._guard:
                if key not in self._sessions:
                    self._drop_idle(key)

    async def remember(self, session: MenuSession) -> None:
        key = (session.user_id, session.chat_id, session.message_id)
        now = self._now()
        updated = (as_utc_datetime(session.updated_at) or self._clock()).timestamp()
        async with self._guard:
            self._store.set(key, session, ttl_s=updated + self._ttl_s - now, now=now)
            self._prune(now)

    async def get(self, user_id: int, chat_id: int, message_id: int) -> MenuSession | None:
        async with self._guard:
            now = self._now()
            self._prune(now)
            return self._store.get((user_id, chat_id, message_id), now=now)

    async def invalidate(self, user_id: int, chat_id: int, message_id: int) -> None:
        key = (user_id, chat_id, message_id)
        async with self._guard:
            self._store.pop(key, None)
            self._drop_idle(key)

    async def accept_revision(
        self, user_id: int, chat_id: int, message_id: int, revision: int
    ) -> bool:
        session = await self.get(user_id, chat_id, message_id)
        return session is not None and session.revision == revision
