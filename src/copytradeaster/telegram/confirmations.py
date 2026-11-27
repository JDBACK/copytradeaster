"""Bounded transport-side single-use confirmation token store."""

from __future__ import annotations

import asyncio
from collections import OrderedDict
from datetime import UTC, datetime, timedelta

from copytradeaster.application.models import Confirmation

DEFAULT_CONFIRMATION_TTL_S = 60.0
REENTRY_CONFIRMATION_TTL_S = 600.0
REENTRY_TOKEN_MAX_BYTES = 32
DEFAULT_MAX_CONFIRMATIONS_PER_USER = 5
DEFAULT_MAX_CONFIRMATIONS_TOTAL = 256


def validate_reentry_token(token: object) -> str | None:
    """Validate an ASCII single-use Re-Entry Prompt token before application dispatch."""
    if not isinstance(token, str):
        return None
    raw = token.strip()
    if (
        not raw
        or not raw.isascii()
        or ":" in raw
        or any(ch.isspace() for ch in raw)
        or len(raw.encode("utf-8")) > REENTRY_TOKEN_MAX_BYTES
    ):
        return None
    return raw


class SingleUseConfirmationStore:
    """Process-local TTL, bounded, and one-shot guard for destructive callback tokens."""

    def __init__(
        self,
        ttl_seconds: float = DEFAULT_CONFIRMATION_TTL_S,
        *,
        max_per_user: int = DEFAULT_MAX_CONFIRMATIONS_PER_USER,
        max_total: int = DEFAULT_MAX_CONFIRMATIONS_TOTAL,
    ) -> None:
        if ttl_seconds <= 0 or max_per_user <= 0 or max_total <= 0:
            raise ValueError("confirmation bounds and TTL must be positive")
        self.ttl_seconds = float(ttl_seconds)
        self._max_per_user = int(max_per_user)
        self._max_total = int(max_total)
        self._items: OrderedDict[
            str, tuple[Confirmation, datetime, int | None, int | None, int | None]
        ] = OrderedDict()
        self._lock = asyncio.Lock()

    def _purge_unlocked(self, now: datetime) -> None:
        expired = [token for token, (_, expires, _, _, _) in self._items.items() if expires <= now]
        for token in expired:
            self._items.pop(token, None)

    async def put(
        self,
        confirmation: Confirmation,
        *,
        user_id: int | None = None,
        chat_id: int | None = None,
        message_id: int | None = None,
    ) -> None:
        now = datetime.now(UTC)
        expires = confirmation.expires_at or (now + timedelta(seconds=self.ttl_seconds))
        if expires.tzinfo is None:
            expires = expires.replace(tzinfo=UTC)
        async with self._lock:
            self._purge_unlocked(now)
            self._items.pop(confirmation.token, None)
            if user_id is not None:
                user_tokens = [
                    token
                    for token, (_, _, bound_user, _, _) in self._items.items()
                    if bound_user == user_id
                ]
                overflow = len(user_tokens) - self._max_per_user + 1
                for stale_token in user_tokens[: max(0, overflow)]:
                    self._items.pop(stale_token, None)
            while len(self._items) >= self._max_total:
                self._items.popitem(last=False)
            self._items[confirmation.token] = (
                confirmation,
                expires,
                user_id,
                chat_id,
                message_id,
            )

    async def consume(
        self,
        token: str,
        *,
        user_id: int | None = None,
        chat_id: int | None = None,
        message_id: int | None = None,
    ) -> Confirmation | None:
        now = datetime.now(UTC)
        async with self._lock:
            self._purge_unlocked(now)
            item = self._items.get(token)
            if item is not None:
                _, _, bound_user, bound_chat, bound_message = item
                if bound_user is not None and (user_id, chat_id, message_id) != (
                    bound_user,
                    bound_chat,
                    bound_message,
                ):
                    return None
                self._items.pop(token, None)
        if item is None:
            return None
        confirmation, expires, _, _, _ = item
        if expires <= now:
            return None
        return confirmation

    async def purge(self) -> None:
        now = datetime.now(UTC)
        async with self._lock:
            self._purge_unlocked(now)


__all__ = [
    "DEFAULT_CONFIRMATION_TTL_S",
    "DEFAULT_MAX_CONFIRMATIONS_PER_USER",
    "DEFAULT_MAX_CONFIRMATIONS_TOTAL",
    "REENTRY_CONFIRMATION_TTL_S",
    "REENTRY_TOKEN_MAX_BYTES",
    "SingleUseConfirmationStore",
    "validate_reentry_token",
]
