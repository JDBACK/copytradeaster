"""Builder (Aster Code) onboarding application service (4-state durable lifecycle)."""

from __future__ import annotations

import asyncio
import secrets
import time
from collections.abc import Awaitable, Callable
from functools import partial

from eth_account import Account

from copytradeaster.logging_utils import get_logger

from . import models as m
from . import providers as prov
from . import submission as sub
from . import validation as val
from .builder_reauth import REAUTH_PENDING_PREFIX as REAUTH_PENDING_PREFIX
from .builder_reauth import prepare_reauth, submit_reauth
from .errors import OnboardingError as _Err
from .errors import OnboardingErrorCode as _E
from .validation import datetime_from_ms as datetime_from_ms
from .validation import validate_builder_record as validate_builder_record

log = get_logger(__name__)
EPHEMERAL_PREFIX = "__builder_preflight_"


def _default_signer() -> tuple[str, str]:
    acc = Account.create()
    key = acc.key.hex()
    return acc.address, (key if key.startswith("0x") else f"0x{key}")


class BuilderOnboardingService(sub.BuilderFlowBase):
    """Prepare, verify, and commit one Builder-authorised follower identity."""

    def __init__(
        self,
        http,
        limiter,
        client_factory: prov.OnboardingClientFactory,
        store: prov.OnboardingStore,
        config: m.BuilderOnboardingConfig | None = None,
        activation: prov.ActivationCallback | None = None,
        *,
        clock_ms: Callable[[], int] | None = None,
        signer_factory: Callable[[], tuple[str, str]] | None = None,
        runtime_client_factory: Callable[
            [str], prov.SignedReadClient | Awaitable[prov.SignedReadClient]
        ]
        | None = None,
    ) -> None:
        self._http, self._limiter = http, limiter
        self._client_factory, self._store, self._activation = client_factory, store, activation
        self._config = config or m.BuilderOnboardingConfig()
        self._clock_ms = clock_ms or (lambda: time.time_ns() // 1_000_000)
        self._signer_factory = signer_factory or _default_signer
        self._runtime_client_factory = runtime_client_factory
        self._user_locks: dict[int, asyncio.Lock] = {}

    def _user_lock(self, user_id: int) -> asyncio.Lock:
        return self._user_locks.setdefault(user_id, asyncio.Lock())

    async def prepare(self, request: m.BuilderPrepareRequest) -> m.BuilderPrepareResult:
        """Validate, generate or resume the signer, and return the wallet signing payload."""
        val.validate_builder_config(self._config)
        if not isinstance(request, m.BuilderPrepareRequest):
            raise _Err(_E.INVALID_INPUT)
        val.validate_telegram_user_id(request.telegram_user_id)
        uid, user_addr = request.telegram_user_id, val.normalize_address(request.user_address)
        val.validate_master_not_same(user_addr, self._config.master_user_address)
        await val.check_identity_conflict(self._store, uid, user_addr, context="builder onboarding")
        now_ms = self._clock_ms()
        async with self._user_lock(uid):
            await self._best_effort(
                self._store.cleanup_expired_prepared_attempts(now_ms),
                "cleanup_expired_prepared_attempts failed",
            )
            res = await self._prepare_or_reuse(
                uid,
                m.stable_account_id(uid),
                user_addr,
                self._signer_factory,
                pid=secrets.token_hex(16),
                now_ms=now_ms,
                can_reuse_inflight=lambda ex: not ex.pending_id.startswith(REAUTH_PENDING_PREFIX),
                can_reuse=lambda ex: (
                    not ex.pending_id.startswith(REAUTH_PENDING_PREFIX)
                    and ex.user_address.lower() == user_addr.lower()
                    and val.attempt_matches_config(ex, self._config)
                ),
            )
        log.info("builder onboarding prepared pending_id=%s", res.pending_id)
        return res

    async def submit(self, request: m.BuilderSubmitRequest) -> m.BuilderOnboardingResult:
        """Verify wallet signature, submit to Aster, preflight, and commit paused."""
        self._validate_submit_head(request)
        async with self._user_lock(request.telegram_user_id):
            a = await self._load_submit_attempt(request, REAUTH_PENDING_PREFIX, expect_reauth=False)
            eid = f"{EPHEMERAL_PREFIX}{a.pending_id}__"
            open_client = partial(
                sub.open_ephemeral_client,
                self._client_factory,
                eid,
                a.user_address,
                a.signer_address,
                a.signer_private_key,
                self._config.trading_chain_id,
                "builder onboarding",
            )
            v, bundle, rec, b_addr, b_name = await sub.advance_builder_attempt(
                self,
                a,
                request.signature,
                open_client,
                eid,
                "builder approveAgent",
                "builder",
                with_bundle=True,
                record_errors=True,
            )
            assert bundle is not None
            acct_id = m.stable_account_id(a.telegram_user_id)
            commit = m.OnboardingCommit(
                acct_id,
                a.telegram_user_id,
                a.user_address,
                a.signer_address,
                a.signer_private_key,
                v,
                bundle,
                False,
                "builder",
                b_addr,
                b_name,
                str(rec.max_fee_rate),
                a.agent_expires_at_ms,
                self._clock_ms(),
            )
            try:
                await self._store.commit_onboarding(commit)
            except Exception:
                log.error("builder onboarding commit failed")
                await self._store.update_builder_attempt_state(
                    a.pending_id, "APPROVED", last_error_code="COMMIT_FAILED"
                )
                raise _Err(_E.COMMIT_FAILED) from None
            a.state = "COMMITTED"
            await self._best_effort(
                self._store.update_builder_attempt_state(a.pending_id, "COMMITTED"),
                "builder committed attempt state update failed",
            )
            await sub.activate_account(self._activation, acct_id, context="builder onboarding")
            await self._best_effort(
                self._store.delete_builder_attempt_by_pending_id(a.pending_id),
                "builder committed attempt cleanup failed",
            )
            log.info("builder onboarding committed account_id=%s paused=True", acct_id)
            return m.BuilderOnboardingResult(
                acct_id,
                m.mask_address(a.user_address),
                m.mask_address(a.signer_address),
                self._config.builder_name,
                self._config.max_fee_rate,
                bundle.position_mode,
                bundle.available_usdt,
                a.agent_expires_at_ms,
                True,
            )

    async def reauthorize_prepare(self, telegram_user_id: int) -> m.BuilderPrepareResult:
        return await prepare_reauth(self, telegram_user_id)

    async def reauthorize_submit(
        self, request: m.BuilderSubmitRequest
    ) -> m.BuilderReauthorizeResult:
        return await submit_reauth(self, request)
