"""Same-signer Builder reauthorization lifecycle (prepare & submit).

Extracted from ``onboarding/builder.py`` so initial onboarding and same-signer
re-approval stay separate, focused modules while sharing validation and
``ApproveAgent`` submission primitives from ``onboarding/common.py``.
"""

from __future__ import annotations

import asyncio
import secrets
from collections.abc import Awaitable, Callable

from copytradeaster.logging_utils import get_logger
from copytradeaster.onboarding.common import (
    attempt_matches_config,
    build_approve_agent_params,
    build_builder_prepare_result,
    datetime_from_ms,
    normalize_address,
    permission_config_from_builder,
    recover_approval_sent,
    submit_approve_agent,
    validate_builder_config,
    validate_builder_record,
    validate_telegram_user_id,
    verify_agent_with_client,
    verify_wallet_signature,
)
from copytradeaster.onboarding.errors import OnboardingError, OnboardingErrorCode
from copytradeaster.onboarding.models import (
    BuilderOnboardingConfig,
    BuilderPrepareResult,
    BuilderReauthorizeResult,
    BuilderSubmitRequest,
    mask_address,
)
from copytradeaster.onboarding.providers import OnboardingStore, SignedReadClient, maybe_await
from copytradeaster.storage.repositories import AgentValidation, BuilderOnboardingAttempt

log = get_logger(__name__)

# Reauthorization attempts reuse the durable attempts table but never mix
# with initial-onboarding attempts: the pending-ID prefix separates the two
# submit paths without polluting the wallet-signed EIP-712 params.
REAUTH_PENDING_PREFIX = "reauth-"


class BuilderReauthorizer:
    """Prepare and verify same-signer re-approval without rotating the signer key."""

    def __init__(
        self,
        *,
        http,
        limiter,
        store: OnboardingStore,
        config: BuilderOnboardingConfig,
        clock_ms: Callable[[], int],
        user_lock: Callable[[int], asyncio.Lock],
        runtime_client_factory: Callable[[str], SignedReadClient | Awaitable[SignedReadClient]]
        | None,
    ) -> None:
        self._http = http
        self._limiter = limiter
        self._store = store
        self._config = config
        self._clock_ms = clock_ms
        self._user_lock = user_lock
        self._runtime_client_factory = runtime_client_factory

    async def prepare(self, telegram_user_id: int) -> BuilderPrepareResult:
        """Build a same-signer re-approval payload for the current identity.

        No new signer is generated: the EIP-712 payload re-authorizes the
        exact current signer/builder/fee cap with a fresh expiry.  The caller
        (application boundary) pauses new entries before invoking this.
        """
        validate_builder_config(self._config)
        validate_telegram_user_id(telegram_user_id)
        ctx = await self._store.get_reauthorize_context(telegram_user_id)
        if ctx is None:
            raise OnboardingError(OnboardingErrorCode.REAUTHORIZE_UNAVAILABLE)
        now_ms = self._clock_ms()
        async with self._user_lock(telegram_user_id):
            existing = await self._store.get_builder_attempt(telegram_user_id)
            if existing is not None:
                same_target = (
                    existing.pending_id.startswith(REAUTH_PENDING_PREFIX)
                    and existing.state == "PREPARED"
                    and now_ms <= existing.approval_deadline_ms
                    and existing.account_id == ctx.account_id
                    and existing.user_address.lower() == ctx.user_address.lower()
                    and existing.signer_address.lower() == ctx.signer_address.lower()
                    and attempt_matches_config(existing, self._config)
                )
                if same_target:
                    return build_builder_prepare_result(existing, self._config)
                await self._store.delete_builder_attempt(telegram_user_id)
            params, agent_expires_at_ms, deadline_ms = build_approve_agent_params(
                self._config,
                user_address=ctx.user_address,
                signer_address=ctx.signer_address,
                now_ms=now_ms,
            )
            attempt = BuilderOnboardingAttempt(
                pending_id=f"{REAUTH_PENDING_PREFIX}{secrets.token_hex(16)}",
                telegram_user_id=telegram_user_id,
                account_id=ctx.account_id,
                user_address=ctx.user_address,
                signer_address=ctx.signer_address,
                signer_private_key="",
                params=params,
                state="PREPARED",
                approval_deadline_ms=deadline_ms,
                agent_expires_at_ms=agent_expires_at_ms,
            )
            await self._store.save_builder_attempt(attempt)
        log.info("builder reauthorization prepared account_id=%s", ctx.account_id)
        return build_builder_prepare_result(attempt, self._config)

    async def submit(self, request: BuilderSubmitRequest) -> BuilderReauthorizeResult:
        """Verify a same-signer re-approval and repair the durable proof.

        The account stays paused: the commit forces ``allow_new_entries=0``.
        A credential replacement/disconnect during the signed reads aborts
        with a typed retry error instead of storing an old proof.
        """
        validate_builder_config(self._config)
        if not isinstance(request, BuilderSubmitRequest):
            raise OnboardingError(OnboardingErrorCode.INVALID_INPUT)
        validate_telegram_user_id(request.telegram_user_id)
        if not isinstance(request.pending_id, str) or not request.pending_id.strip():
            raise OnboardingError(OnboardingErrorCode.INVALID_INPUT)
        pending_id = request.pending_id.strip()
        if not pending_id.startswith(REAUTH_PENDING_PREFIX):
            raise OnboardingError(OnboardingErrorCode.APPROVAL_UNKNOWN)

        async with self._user_lock(request.telegram_user_id):
            attempt = await self._store.get_builder_attempt_by_pending_id(pending_id)
            if attempt is None or attempt.telegram_user_id != request.telegram_user_id:
                raise OnboardingError(OnboardingErrorCode.APPROVAL_UNKNOWN)
            ctx = await self._store.get_reauthorize_context(request.telegram_user_id)
            if ctx is None:
                raise OnboardingError(OnboardingErrorCode.REAUTHORIZE_UNAVAILABLE)
            if (
                attempt.account_id != ctx.account_id
                or attempt.user_address.lower() != ctx.user_address.lower()
                or attempt.signer_address.lower() != ctx.signer_address.lower()
            ):
                raise OnboardingError(OnboardingErrorCode.IDENTITY_CHANGED)
            now_ms = self._clock_ms()

            if attempt.state == "PREPARED":
                if now_ms > attempt.approval_deadline_ms:
                    raise OnboardingError(OnboardingErrorCode.APPROVAL_EXPIRED)
                signature = verify_wallet_signature(
                    attempt,
                    expected_user_address=ctx.user_address,
                    signature_raw=request.signature,
                    registration_chain_id=self._config.registration_chain_id,
                )
                await submit_approve_agent(
                    self._http,
                    self._limiter,
                    self._store,
                    self._config,
                    attempt,
                    signature,
                    context="builder reapproval",
                )

            if attempt.state == "APPROVAL_SENT":
                client = await self._open_runtime_client(ctx.account_id)
                await recover_approval_sent(
                    client,
                    self._store,
                    attempt,
                    ctx.account_id,
                    now_ms=now_ms,
                    context="builder reauthorization",
                )

            if attempt.state != "APPROVED":
                raise OnboardingError(OnboardingErrorCode.AGENT_NOT_CONFIRMED)

            expected_version = await self._store.account_version(ctx.account_id)
            if not expected_version:
                raise OnboardingError(OnboardingErrorCode.IDENTITY_CHANGED)
            client = await self._open_runtime_client(ctx.account_id)
            validation = await verify_agent_with_client(
                client,
                ctx.account_id,
                ctx.signer_address,
                permission_config_from_builder(self._config),
                checked_at_ms=self._clock_ms(),
                context="builder reauthorization",
            )
            try:
                records = await client.builder(ctx.account_id)
            except OnboardingError:
                raise
            except Exception as exc:
                code = getattr(exc, "code", None)
                raise OnboardingError(
                    OnboardingErrorCode.SIGNED_READ_FAILED,
                    exchange_code=code if isinstance(code, int) else None,
                ) from None
            record = validate_builder_record(
                records,
                user_address=ctx.user_address,
                builder_address=self._config.builder_address,
                max_fee_rate=self._config.max_fee_rate,
            )
            builder_name = (
                record.builder_name.strip()
                if isinstance(record.builder_name, str) and record.builder_name.strip()
                else self._config.builder_name
            )
            verified_at_ms = self._clock_ms()
            agent_validation = AgentValidation(
                signer_address=validation.signer_address,
                can_read=validation.can_read,
                can_perp_trade=validation.can_perp_trade,
                can_withdraw=validation.can_withdraw,
                expired_ms=validation.expired_ms,
                ip_whitelist=validation.ip_whitelist,
                status="VALID",
                checked_at=datetime_from_ms(verified_at_ms),
                last_error_code=None,
            )
            try:
                await self._store.commit_reauthorization(
                    account_id=ctx.account_id,
                    telegram_user_id=request.telegram_user_id,
                    validation=agent_validation,
                    builder_address=normalize_address(str(record.builder_address)),
                    builder_name=builder_name,
                    builder_max_fee_rate=str(record.max_fee_rate),
                    builder_agent_expires_at_ms=validation.expired_ms,
                    builder_verified_at=datetime_from_ms(verified_at_ms),
                    expected_version=expected_version,
                )
            except ValueError:
                raise OnboardingError(OnboardingErrorCode.IDENTITY_CHANGED) from None

            try:
                await self._store.delete_builder_attempt_by_pending_id(attempt.pending_id)
            except Exception:
                log.warning("builder reauthorization attempt cleanup failed")
            log.info("builder reauthorization committed account_id=%s paused=True", ctx.account_id)
            return BuilderReauthorizeResult(
                account_id=ctx.account_id,
                masked_user_address=mask_address(ctx.user_address),
                masked_signer_address=mask_address(ctx.signer_address),
                builder_name=builder_name,
                max_fee_rate=str(record.max_fee_rate),
                agent_expires_at_ms=validation.expired_ms,
                paused=True,
            )

    async def _open_runtime_client(self, account_id: str) -> SignedReadClient:
        if self._runtime_client_factory is None:
            raise OnboardingError(OnboardingErrorCode.SIGNED_READ_FAILED)
        try:
            client = await maybe_await(self._runtime_client_factory(account_id))
        except OnboardingError:
            raise
        except Exception:
            log.warning("builder reauthorization client construction failed")
            raise OnboardingError(OnboardingErrorCode.SIGNED_READ_FAILED) from None
        return client  # type: ignore[return-value]


__all__ = ["BuilderReauthorizer", "REAUTH_PENDING_PREFIX"]
