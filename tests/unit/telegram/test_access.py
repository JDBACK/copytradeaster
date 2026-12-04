from __future__ import annotations

import pytest

from copytradeaster.telegram.access import (
    AccessDecisionAction,
    AccessDecisionCallback,
    CaptchaChallengeStore,
    CaptchaRateLimitedError,
    CaptchaResult,
    GuestAccessAction,
    GuestAccessCallback,
)
from tests.conftest import FakeClock


def _answer(prompt: str) -> int:
    left, right = (int(v.strip()) for v in prompt.removesuffix("= ?").split("+"))
    return left + right


@pytest.mark.asyncio
async def test_captcha_is_bound_single_use_expires_and_rate_limits() -> None:
    clock = FakeClock(mono=100.0)
    store = CaptchaChallengeStore(
        monotonic=clock.monotonic, ttl_seconds=10, max_attempts=3, cooldown_seconds=60
    )
    ch = await store.begin(7, 42)
    ans = _answer(ch.prompt)

    assert await store.verify(8, 42, ch.token, ans) is CaptchaResult.EXPIRED
    assert await store.verify(7, 43, ch.token, ans) is CaptchaResult.EXPIRED
    assert await store.verify(7, 42, ch.token, ans) is CaptchaResult.CORRECT
    assert await store.verify(7, 42, ch.token, ans) is CaptchaResult.EXPIRED

    for expected in (CaptchaResult.WRONG, CaptchaResult.WRONG, CaptchaResult.BLOCKED):
        cur = await store.begin(7, 42, force_new=True)
        wrong = next(v for v in cur.choices if v != _answer(cur.prompt))
        assert await store.verify(7, 42, cur.token, wrong) is expected
    with pytest.raises(CaptchaRateLimitedError):
        await store.begin(7, 42)

    clock.advance(61)
    assert (await store.begin(7, 42)).user_id == 7


@pytest.mark.asyncio
async def test_captcha_expiration_and_callback_budgets() -> None:
    clock = FakeClock(mono=100.0)
    store = CaptchaChallengeStore(monotonic=clock.monotonic, ttl_seconds=5)
    ch = await store.begin(7, 42)
    clock.advance(6)
    assert await store.verify(7, 42, ch.token, ch.choices[0]) is CaptchaResult.EXPIRED

    guest = GuestAccessCallback(action=GuestAccessAction.ANSWER, token="x" * 16, choice=18).pack()
    decision = AccessDecisionCallback(
        action=AccessDecisionAction.APPROVE, request_id=2_147_483_647
    ).pack()
    assert len(guest.encode()) <= 64
    assert len(decision.encode()) <= 64
