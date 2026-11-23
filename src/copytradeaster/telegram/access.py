"""Bounded ephemeral human-check state, admin alert throttling, and typed callbacks."""

from __future__ import annotations

import asyncio
import secrets
import time
from collections import OrderedDict, deque
from collections.abc import Callable
from dataclasses import dataclass
from enum import StrEnum
from random import SystemRandom
from typing import Literal

from aiogram.filters.callback_data import CallbackData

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
    expires_at: float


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
        if ttl_seconds <= 0 or attempt_window_seconds <= 0 or cooldown_seconds <= 0:
            raise ValueError("captcha time limits must be positive")
        if max_attempts <= 0 or max_entries <= 0:
            raise ValueError("captcha attempt and entry limits must be positive")
        self._ttl = float(ttl_seconds)
        self._max_attempts = int(max_attempts)
        self._attempt_window = float(attempt_window_seconds)
        self._cooldown = float(cooldown_seconds)
        self._max_entries = int(max_entries)
        self._monotonic = monotonic
        self._records: OrderedDict[int, _CaptchaRecord] = OrderedDict()
        self._failures: OrderedDict[int, list[float]] = OrderedDict()
        self._blocked_until: OrderedDict[int, float] = OrderedDict()
        self._lock = asyncio.Lock()
        self._random = SystemRandom()

    def _prune_unlocked(self, now: float) -> None:
        for uid, rec in tuple(self._records.items()):
            if rec.expires_at <= now:
                self._records.pop(uid, None)
        for uid, until in tuple(self._blocked_until.items()):
            if until <= now:
                self._blocked_until.pop(uid, None)
        for uid, stamps in tuple(self._failures.items()):
            fresh = [stamp for stamp in stamps if now - stamp <= self._attempt_window]
            if fresh:
                self._failures[uid] = fresh
            else:
                self._failures.pop(uid, None)

        while len(self._records) > self._max_entries:
            self._records.popitem(last=False)
        while len(self._failures) > self._max_entries:
            self._failures.popitem(last=False)
        while len(self._blocked_until) > self._max_entries:
            self._blocked_until.popitem(last=False)

    async def begin(
        self,
        user_id: int,
        chat_id: int,
        *,
        force_new: bool = False,
    ) -> CaptchaChallenge:
        now = self._monotonic()
        async with self._lock:
            self._prune_unlocked(now)
            blocked_until = self._blocked_until.get(user_id, 0.0)
            if blocked_until > now:
                raise CaptchaRateLimitedError(int(blocked_until - now) + 1)
            self._blocked_until.pop(user_id, None)
            current = self._records.get(user_id)
            if (
                not force_new
                and current is not None
                and current.challenge.chat_id == chat_id
                and current.expires_at > now
            ):
                self._records.move_to_end(user_id)
                return current.challenge

            left = self._random.randint(2, 9)
            right = self._random.randint(2, 9)
            answer = left + right
            nearby = [answer - 2, answer - 1, answer + 1, answer + 2, answer + 3]
            self._random.shuffle(nearby)
            choices = [answer, *nearby[:3]]
            self._random.shuffle(choices)
            challenge = CaptchaChallenge(
                token=secrets.token_urlsafe(6),
                user_id=int(user_id),
                chat_id=int(chat_id),
                prompt=f"{left} + {right} = ?",
                choices=tuple(choices),
            )
            self._records[user_id] = _CaptchaRecord(
                challenge=challenge,
                answer=answer,
                expires_at=now + self._ttl,
            )
            self._records.move_to_end(user_id)
            self._prune_unlocked(now)
            return challenge

    async def verify(
        self,
        user_id: int,
        chat_id: int,
        token: str,
        choice: int,
    ) -> CaptchaResult:
        now = self._monotonic()
        async with self._lock:
            self._prune_unlocked(now)
            blocked_until = self._blocked_until.get(user_id, 0.0)
            if blocked_until > now:
                return CaptchaResult.BLOCKED
            record = self._records.get(user_id)
            if (
                record is None
                or record.challenge.user_id != user_id
                or record.challenge.chat_id != chat_id
                or not secrets.compare_digest(record.challenge.token, str(token))
            ):
                return CaptchaResult.EXPIRED
            if record.expires_at <= now:
                self._records.pop(user_id, None)
                return CaptchaResult.EXPIRED

            self._records.pop(user_id, None)
            if int(choice) == record.answer:
                self._failures.pop(user_id, None)
                self._blocked_until.pop(user_id, None)
                return CaptchaResult.CORRECT

            failures = [
                value
                for value in self._failures.get(user_id, ())
                if now - value <= self._attempt_window
            ]
            failures.append(now)
            if len(failures) >= self._max_attempts:
                self._failures.pop(user_id, None)
                self._blocked_until[user_id] = now + self._cooldown
                self._blocked_until.move_to_end(user_id)
                self._prune_unlocked(now)
                return CaptchaResult.BLOCKED
            self._failures[user_id] = failures
            self._failures.move_to_end(user_id)
            self._prune_unlocked(now)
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
        self._window = float(window_seconds)
        self._max_direct = int(max_direct)
        self._monotonic = monotonic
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


__all__ = [
    "ADMIN_ALERT_MAX_DIRECT",
    "ADMIN_ALERT_WINDOW_S",
    "DEFAULT_MAX_CAPTCHA_ENTRIES",
    "AccessDecisionAction",
    "AccessDecisionCallback",
    "AdminAlertThrottler",
    "CaptchaChallenge",
    "CaptchaChallengeStore",
    "CaptchaRateLimitedError",
    "CaptchaResult",
    "GuestAccessAction",
    "GuestAccessCallback",
]
