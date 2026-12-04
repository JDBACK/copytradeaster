"""Bounded transport-side single-use confirmation token store."""

from __future__ import annotations

import asyncio
from datetime import UTC, datetime

from copytradeaster.application.models import Confirmation
from copytradeaster.domain.coercion import BoundedTTLMap, as_utc_datetime

DEFAULT_CONFIRMATION_TTL_S = 60.0
REENTRY_CONFIRMATION_TTL_S = 600.0
REENTRY_TOKEN_MAX_BYTES = 32
DEFAULT_MAX_CONFIRMATIONS_PER_USER = 5
DEFAULT_MAX_CONFIRMATIONS_TOTAL = 256
_Entry = tuple[Confirmation, int | None, int | None, int | None]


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


def _utc_now() -> float:
    return datetime.now(UTC).timestamp()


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
        self.ttl_seconds, self._max_per_user = float(ttl_seconds), int(max_per_user)
        self._store: BoundedTTLMap[str, _Entry] = BoundedTTLMap(
            ttl_s=self.ttl_seconds, max_entries=int(max_total), clock=_utc_now
        )
        self._items = self._store._entries
        self._lock = asyncio.Lock()

    async def put(
        self,
        confirmation: Confirmation,
        *,
        user_id: int | None = None,
        chat_id: int | None = None,
        message_id: int | None = None,
    ) -> None:
        now = _utc_now()
        exp = as_utc_datetime(confirmation.expires_at)
        ttl_s = exp.timestamp() - now if exp is not None else self.ttl_seconds
        async with self._lock:
            self._store.prune(now)
            self._store.pop(confirmation.token, None)
            if user_id is not None:
                tokens = [t for t, ((_, bu, _, _), _) in self._items.items() if bu == user_id]
                for stale in tokens[: max(0, len(tokens) - self._max_per_user + 1)]:
                    self._store.pop(stale, None)
            entry = (confirmation, user_id, chat_id, message_id)
            self._store.set(confirmation.token, entry, ttl_s=ttl_s, now=now)

    async def consume(
        self,
        token: str,
        *,
        user_id: int | None = None,
        chat_id: int | None = None,
        message_id: int | None = None,
    ) -> Confirmation | None:
        now = _utc_now()
        async with self._lock:
            self._store.prune(now)
            if (entry := self._store.get(token, now=now)) is None:
                return None
            confirmation, bu, bc, bm = entry
            if bu is not None and (user_id, chat_id, message_id) != (bu, bc, bm):
                return None
            self._store.pop(token, None)
            return confirmation

    async def purge(self) -> None:
        async with self._lock:
            self._store.prune(_utc_now())
