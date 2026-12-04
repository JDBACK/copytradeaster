"""Bounded ephemeral human-check state, admin alert throttling, and typed callbacks."""

from __future__ import annotations

import asyncio
import secrets
import time
from collections import deque
from collections.abc import Callable
from dataclasses import dataclass
from enum import StrEnum
from random import SystemRandom
from typing import Any, Literal

from aiogram.filters.callback_data import CallbackData

from copytradeaster.domain.coercion import BoundedTTLMap

DEFAULT_MAX_CAPTCHA_ENTRIES = 2048
ADMIN_ALERT_WINDOW_S = 300.0
ADMIN_ALERT_MAX_DIRECT = 3


class GuestAccessAction(StrEnum):
    ANSWER = "a"
    RETRY = "r"
    STATUS = "s"


class GuestAccessCallback(CallbackData, prefix="g", sep=":"):
    action: GuestAccessAction
    token: str = ""
    choice: int = 0


class AccessDecisionAction(StrEnum):
    APPROVE = "a"
    REJECT = "r"


class AccessDecisionCallback(CallbackData, prefix="q", sep=":"):
    action: AccessDecisionAction
    request_id: int


class CaptchaResult(StrEnum):
    CORRECT = "correct"
    WRONG = "wrong"
    EXPIRED = "expired"
    BLOCKED = "blocked"


class CaptchaRateLimitedError(RuntimeError):
    def __init__(self, retry_after_seconds: int) -> None:
        super().__init__("captcha attempts are temporarily limited")
        self.retry_after_seconds = max(1, int(retry_after_seconds))


@dataclass(frozen=True, slots=True)
class CaptchaChallenge:
    token: str
    user_id: int
    chat_id: int
    prompt: str
    choices: tuple[int, ...]


@dataclass(frozen=True, slots=True)
class _CaptchaRecord:
    challenge: CaptchaChallenge
    answer: int


class CaptchaChallengeStore:
    """Bounded process-local challenge store per Telegram user with cooldown."""

    def __init__(
        self,
        *,
        ttl_seconds: float = 300.0,
        max_attempts: int = 3,
        attempt_window_seconds: float = 300.0,
        cooldown_seconds: float = 60.0,
        max_entries: int = DEFAULT_MAX_CAPTCHA_ENTRIES,
        monotonic: Callable[[], float] = time.monotonic,
    ) -> None:
        bounds = (ttl_seconds, attempt_window_seconds, cooldown_seconds, max_attempts, max_entries)
        if min(bounds) <= 0:
            raise ValueError("captcha limits must be positive")
        self._max_attempts, self._attempt_window = int(max_attempts), float(attempt_window_seconds)
        self._cooldown, self._monotonic = float(cooldown_seconds), monotonic

        def _ttl(ttl: float) -> BoundedTTLMap[int, Any]:
            return BoundedTTLMap(ttl_s=ttl, max_entries=max_entries, clock=monotonic)

        self._store: BoundedTTLMap[int, _CaptchaRecord] = _ttl(ttl_seconds)
        self._failures: BoundedTTLMap[int, list[float]] = _ttl(attempt_window_seconds)
        self._blocked: BoundedTTLMap[int, float] = _ttl(cooldown_seconds)
        self._records = self._store._entries
        self._lock, self._random = asyncio.Lock(), SystemRandom()

    def _prune(self, now: float) -> None:
        for store in (self._store, self._failures, self._blocked):
            store.prune(now)

    async def begin(
        self, user_id: int, chat_id: int, *, force_new: bool = False
    ) -> CaptchaChallenge:
        now = self._monotonic()
        async with self._lock:
            self._prune(now)
            if (until := self._blocked.get(user_id, now=now)) is not None:
                raise CaptchaRateLimitedError(int(until - now) + 1)
            if (
                not force_new
                and (cur := self._store.get(user_id, now=now))
                and cur.challenge.chat_id == chat_id
            ):
                return cur.challenge
            left, right = self._random.randint(2, 9), self._random.randint(2, 9)
            ans = left + right
            choices = [ans, *self._random.sample([ans - 2, ans - 1, ans + 1, ans + 2, ans + 3], 3)]
            self._random.shuffle(choices)
            tok, prompt = secrets.token_urlsafe(6), f"{left} + {right} = ?"
            ch = CaptchaChallenge(tok, int(user_id), int(chat_id), prompt, tuple(choices))
            self._store.set(user_id, _CaptchaRecord(ch, ans), now=now)
            return ch

    async def verify(self, user_id: int, chat_id: int, token: str, choice: int) -> CaptchaResult:
        now = self._monotonic()
        async with self._lock:
            self._prune(now)
            if self._blocked.get(user_id, now=now) is not None:
                return CaptchaResult.BLOCKED
            rec = self._store.get(user_id, now=now)
            if (
                rec is None
                or (rec.challenge.user_id, rec.challenge.chat_id) != (user_id, chat_id)
                or not secrets.compare_digest(rec.challenge.token, str(token))
            ):
                return CaptchaResult.EXPIRED
            self._store.pop(user_id, None)
            if int(choice) == rec.answer:
                self._failures.pop(user_id, None)
                self._blocked.pop(user_id, None)
                return CaptchaResult.CORRECT
            prev = self._failures.get(user_id, now=now) or ()
            stamps = [t for t in prev if now - t <= self._attempt_window] + [now]
            if len(stamps) >= self._max_attempts:
                self._failures.pop(user_id, None)
                self._blocked.set(user_id, now + self._cooldown, now=now)
                return CaptchaResult.BLOCKED
            self._failures.set(user_id, stamps, now=now)
            return CaptchaResult.WRONG


class AdminAlertThrottler:
    """Throttle direct admin access-request DM bursts (SEC-14)."""

    def __init__(
        self,
        *,
        window_seconds: float = ADMIN_ALERT_WINDOW_S,
        max_direct: int = ADMIN_ALERT_MAX_DIRECT,
        monotonic: Callable[[], float] = time.monotonic,
    ) -> None:
        if window_seconds <= 0 or max_direct <= 0:
            raise ValueError("admin alert throttle bounds must be positive")
        self._window, self._max_direct, self._monotonic = (
            float(window_seconds),
            int(max_direct),
            monotonic,
        )
        self._sent_at: deque[float] = deque()
        self._digest_sent_at: float | None = None

    def decide(self) -> Literal["direct", "digest", "suppress"]:
        now = self._monotonic()
        cutoff = now - self._window
        while self._sent_at and self._sent_at[0] <= cutoff:
            self._sent_at.popleft()
        if self._digest_sent_at is not None and self._digest_sent_at <= cutoff:
            self._digest_sent_at = None
        if len(self._sent_at) < self._max_direct:
            self._sent_at.append(now)
            return "direct"
        if self._digest_sent_at is None:
            self._digest_sent_at = now
            return "digest"
        return "suppress"
