"""Bounded process-local menu session store and view value objects."""

from __future__ import annotations

import asyncio
from collections import OrderedDict
from collections.abc import AsyncIterator, Callable
from contextlib import asynccontextmanager
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta

from aiogram.types import InlineKeyboardMarkup

from copytradeaster.telegram.menu.callbacks import Screen

DEFAULT_MAX_MENU_SESSIONS = 512
DEFAULT_MENU_SESSION_TTL_S = 24 * 3600.0


@dataclass(frozen=True, slots=True)
class MenuView:
    screen: Screen
    text: str
    markup: InlineKeyboardMarkup
    revision: int

    def __post_init__(self) -> None:
        # Telegram applies the 4096-character limit after entity parsing.  All
        # Stage 2 views use plain text, so a deterministic clip is sufficient
        # and prevents a dynamic activity/detail value from breaking a render.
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
        self._max_entries = int(max_entries)
        self._ttl = timedelta(seconds=float(ttl_seconds))
        self._clock = clock
        self._sessions: OrderedDict[tuple[int, int, int], MenuSession] = OrderedDict()
        self._locks: dict[tuple[int, int, int], asyncio.Lock] = {}
        self._guard = asyncio.Lock()

    def _drop_lock_if_idle(self, key: tuple[int, int, int]) -> None:
        lock = self._locks.get(key)
        if lock is not None and not lock.locked():
            self._locks.pop(key, None)

    def _prune_unlocked(self) -> None:
        cutoff = self._clock() - self._ttl
        expired = [
            key
            for key, session in self._sessions.items()
            if (
                session.updated_at.astimezone(UTC)
                if session.updated_at.tzinfo is not None
                else session.updated_at.replace(tzinfo=UTC)
            )
            <= cutoff
        ]
        for key in expired:
            self._sessions.pop(key, None)
            self._drop_lock_if_idle(key)

        while len(self._sessions) > self._max_entries:
            evicted_key, _ = self._sessions.popitem(last=False)
            self._drop_lock_if_idle(evicted_key)

        # Clean up any idle locks orphaned from invalidated or expired anchors.
        for key in tuple(self._locks):
            if key not in self._sessions:
                self._drop_lock_if_idle(key)

    async def _lock_for(self, key: tuple[int, int, int]) -> asyncio.Lock:
        async with self._guard:
            self._prune_unlocked()
            return self._locks.setdefault(key, asyncio.Lock())

    @asynccontextmanager
    async def serialized(self, user_id: int, chat_id: int, message_id: int) -> AsyncIterator[None]:
        key = (user_id, chat_id, message_id)
        lock = await self._lock_for(key)
        try:
            async with lock:
                yield
        finally:
            async with self._guard:
                if key not in self._sessions:
                    self._drop_lock_if_idle(key)

    async def remember(self, session: MenuSession) -> None:
        key = (session.user_id, session.chat_id, session.message_id)
        async with self._guard:
            self._sessions[key] = session
            self._sessions.move_to_end(key)
            self._prune_unlocked()

    async def get(self, user_id: int, chat_id: int, message_id: int) -> MenuSession | None:
        key = (user_id, chat_id, message_id)
        async with self._guard:
            self._prune_unlocked()
            session = self._sessions.get(key)
            if session is not None:
                self._sessions.move_to_end(key)
            return session

    async def invalidate(self, user_id: int, chat_id: int, message_id: int) -> None:
        key = (user_id, chat_id, message_id)
        async with self._guard:
            self._sessions.pop(key, None)
            self._drop_lock_if_idle(key)

    async def accept_revision(
        self,
        user_id: int,
        chat_id: int,
        message_id: int,
        revision: int,
    ) -> bool:
        session = await self.get(user_id, chat_id, message_id)
        return session is not None and session.revision == revision


__all__ = [
    "DEFAULT_MAX_MENU_SESSIONS",
    "DEFAULT_MENU_SESSION_TTL_S",
    "MenuSession",
    "MenuSessionStore",
    "MenuView",
]
