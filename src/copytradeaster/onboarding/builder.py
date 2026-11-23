"""Builder (Aster Code) onboarding application service — Stage 3 part 1.

The backend generates and stores the per-user signer key; the user's main
wallet only signs the ApproveAgent registration payload (combined ApproveBuilder
fields included).  Shared validation, ``ApproveAgent`` submission, and recovery
helpers live in ``onboarding/common.py``; same-signer reauthorization lives in
``onboarding/builder_reauth.py``.
"""

from __future__ import annotations

import asyncio
import secrets
import time
from collections.abc import Awaitable, Callable

from eth_account import Account

from copytradeaster.domain.models import TradingIdentity
from copytradeaster.logging_utils import get_logger
from copytradeaster.onboarding.builder_reauth import REAUTH_PENDING_PREFIX, BuilderReauthorizer
from copytradeaster.onboarding.common import (
    activate_account,
    attempt_matches_config,
    build_approve_agent_params,
    build_builder_prepare_result,
    check_identity_conflict,
    datetime_from_ms,
    normalize_address,
    permission_config_from_builder,
    read_signed_bundle,
    recover_approval_sent,
    submit_approve_agent,
    validate_builder_config,
    validate_builder_record,
    validate_master_not_same,
    validate_signed_bundle,
    validate_telegram_user_id,
    verify_agent_with_client,
    verify_wallet_signature,
)
from copytradeaster.onboarding.errors import OnboardingError, OnboardingErrorCode
from copytradeaster.onboarding.models import (
    BuilderAttestation,
    BuilderOnboardingConfig,
    BuilderOnboardingResult,
    BuilderPrepareRequest,
    BuilderPrepareResult,
    BuilderReauthorizeResult,
    BuilderSubmitRequest,
    OnboardingCommit,
    mask_address,
    stable_account_id,
)
from copytradeaster.onboarding.providers import (
    ActivationCallback,
    EphemeralIdentityProvider,
    EphemeralKeyProvider,
    OnboardingClientFactory,
    OnboardingStore,
    SignedReadClient,
    maybe_await,
)
from copytradeaster.storage.repositories import BuilderOnboardingAttempt

log = get_logger(__name__)

EPHEMERAL_PREFIX = "__builder_preflight_"


def _default_signer() -> tuple[str, str]:
    account = Account.create()
    key = account.key.hex()
    return account.address, (key if key.startswith("0x") else f"0x{key}")


class BuilderOnboardingService:
    """Prepare, verify, and commit one Builder-authorised follower identity."""

    def __init__(
        self,
        http,
        limiter,
        client_factory: OnboardingClientFactory,
        store: OnboardingStore,
        config: BuilderOnboardingConfig | None = None,
        activation: ActivationCallback | None = None,
        *,
        clock_ms: Callable[[], int] | None = None,
        signer_factory: Callable[[], tuple[str, str]] | None = None,
        runtime_client_factory: Callable[[str], SignedReadClient | Awaitable[SignedReadClient]]
        | None = None,
    ) -> None:
        self._http = http
        self._limiter = limiter
        self._client_factory = client_factory
        self._store = store
        self._config = config or BuilderOnboardingConfig()
        self._activation = activation
        self._clock_ms = clock_ms or (lambda: time.time_ns() // 1_000_000)
        self._signer_factory = signer_factory or _default_signer
        self._user_locks: dict[int, asyncio.Lock] = {}
        self._reauthorizer = BuilderReauthorizer(
            http=http,
            limiter=limiter,
            store=store,
            config=self._config,
            clock_ms=self._clock_ms,
            user_lock=self._user_lock,
            runtime_client_factory=runtime_client_factory,
        )

    def _user_lock(self, user_id: int) -> asyncio.Lock:
        if user_id not in self._user_locks:
            self._user_locks[user_id] = asyncio.Lock()
        return self._user_locks[user_id]

    # --- prepare --------------------------------------------------------------

    async def prepare(self, request: BuilderPrepareRequest) -> BuilderPrepareResult:
        """Validate, generate or resume the signer, and return the wallet signing payload."""
        validate_builder_config(self._config)
        if not isinstance(request, BuilderPrepareRequest):
            raise OnboardingError(OnboardingErrorCode.INVALID_INPUT)
        validate_telegram_user_id(request.telegram_user_id)
        user_address = normalize_address(request.user_address)
        validate_master_not_same(user_address, self._config.master_user_address)
        await check_identity_conflict(
            self._store,
            request.telegram_user_id,
            user_address,
            context="builder onboarding",
        )

        now_ms = self._clock_ms()
        async with self._user_lock(request.telegram_user_id):
            try:
                await self._store.cleanup_expired_prepared_attempts(now_ms)
            except Exception:
                log.warning("cleanup_expired_prepared_attempts failed")

            existing = await self._store.get_builder_attempt(request.telegram_user_id)
            if existing is not None:
                if existing.state == "PREPARED":
                    if (
                        not existing.pending_id.startswith(REAUTH_PENDING_PREFIX)
                        and now_ms <= existing.approval_deadline_ms
                        and existing.user_address.lower() == user_address.lower()
                        and attempt_matches_config(existing, self._config)
                    ):
                        log.info(
                            "builder onboarding returned existing prepared pending_id=%s ttl_s=%s",
                            existing.pending_id,
                            self._config.approval_ttl_s,
                        )
                        return build_builder_prepare_result(existing, self._config)
                    await self._store.delete_builder_attempt(request.telegram_user_id)
                elif existing.state in {"APPROVAL_SENT", "APPROVED"}:
                    log.info(
                        "builder onboarding returned in-flight/approved pending_id=%s state=%s",
                        existing.pending_id,
                        existing.state,
                    )
                    return build_builder_prepare_result(existing, self._config)

            signer_address, signer_private_key = self._signer_factory()
            params, agent_expires_at_ms, deadline_ms = build_approve_agent_params(
                self._config,
                user_address=user_address,
                signer_address=signer_address,
                now_ms=now_ms,
            )
            pending_id = secrets.token_hex(16)
            attempt = BuilderOnboardingAttempt(
                pending_id=pending_id,
                telegram_user_id=request.telegram_user_id,
                account_id=stable_account_id(request.telegram_user_id),
                user_address=user_address,
                signer_address=signer_address,
                signer_private_key=signer_private_key,
                params=params,
                state="PREPARED",
                approval_deadline_ms=deadline_ms,
                agent_expires_at_ms=agent_expires_at_ms,
            )
            await self._store.save_builder_attempt(attempt)

        log.info(
            "builder onboarding prepared pending_id=%s approval_ttl_s=%s",
            pending_id,
            self._config.approval_ttl_s,
        )
        return build_builder_prepare_result(attempt, self._config)

    # --- submit ---------------------------------------------------------------

    async def submit(self, request: BuilderSubmitRequest) -> BuilderOnboardingResult:
        """Verify the wallet signature, submit to Aster, preflight, commit paused."""
        validate_builder_config(self._config)
        if not isinstance(request, BuilderSubmitRequest):
            raise OnboardingError(OnboardingErrorCode.INVALID_INPUT)
        validate_telegram_user_id(request.telegram_user_id)
        if not isinstance(request.pending_id, str) or not request.pending_id.strip():
            raise OnboardingError(OnboardingErrorCode.INVALID_INPUT)

        async with self._user_lock(request.telegram_user_id):
            pending_id = request.pending_id.strip()
            if pending_id.startswith(REAUTH_PENDING_PREFIX):
                raise OnboardingError(OnboardingErrorCode.APPROVAL_UNKNOWN)
            attempt = await self._store.get_builder_attempt_by_pending_id(pending_id)
            if attempt is None or attempt.telegram_user_id != request.telegram_user_id:
                raise OnboardingError(OnboardingErrorCode.APPROVAL_UNKNOWN)

            now_ms = self._clock_ms()
            if attempt.state == "PREPARED":
                if now_ms > attempt.approval_deadline_ms:
                    raise OnboardingError(OnboardingErrorCode.APPROVAL_EXPIRED)
                signature = verify_wallet_signature(
                    attempt,
                    expected_user_address=attempt.user_address,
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
                    context="builder approveAgent",
                )

            if attempt.state == "APPROVAL_SENT":
                client = await self._open_verify_client(attempt)
                await recover_approval_sent(
                    client,
                    self._store,
                    attempt,
                    self._ephemeral_id(attempt),
                    now_ms=now_ms,
                    context="builder",
                )

            if attempt.state != "APPROVED":
                raise OnboardingError(OnboardingErrorCode.AGENT_NOT_CONFIRMED)

            client = await self._open_verify_client(attempt)
            ephemeral_id = self._ephemeral_id(attempt)
            validation = await verify_agent_with_client(
                client,
                ephemeral_id,
                attempt.signer_address,
                permission_config_from_builder(self._config),
                checked_at_ms=self._clock_ms(),
                context="builder",
            )
            bundle = await read_signed_bundle(client, ephemeral_id, context="builder")
            try:
                validate_signed_bundle(
                    bundle, expected_position_mode=self._config.expected_position_mode
                )
            except OnboardingError as exc:
                await self._store.update_builder_attempt_state(
                    attempt.pending_id, "APPROVED", last_error_code=exc.code.value
                )
                raise
            try:
                attestation = await self._verify_builder(client, attempt)
            except OnboardingError as exc:
                await self._store.update_builder_attempt_state(
                    attempt.pending_id, "APPROVED", last_error_code=exc.code.value
                )
                raise

            commit = OnboardingCommit(
                account_id=stable_account_id(attempt.telegram_user_id),
                telegram_user_id=attempt.telegram_user_id,
                user_address=attempt.user_address,
                signer_address=attempt.signer_address,
                signer_private_key=attempt.signer_private_key,
                validation=validation,
                read_bundle=bundle,
                allow_new_entries=False,
                identity_source="builder",
                builder_address=attestation.builder_address,
                builder_name=attestation.builder_name,
                builder_max_fee_rate=attestation.max_fee_rate,
                builder_agent_expires_at_ms=attestation.agent_expires_at_ms,
                builder_verified_at_ms=attestation.verified_at_ms,
            )
            try:
                await self._store.commit_onboarding(commit)
            except Exception:
                log.error("builder onboarding commit failed")
                await self._store.update_builder_attempt_state(
                    attempt.pending_id, "APPROVED", last_error_code="COMMIT_FAILED"
                )
                raise OnboardingError(OnboardingErrorCode.COMMIT_FAILED) from None

            account_id = commit.account_id
            attempt.state = "COMMITTED"
            try:
                await self._store.update_builder_attempt_state(attempt.pending_id, "COMMITTED")
            except Exception:
                log.warning("builder committed attempt state update failed")

            await activate_account(self._activation, account_id, context="builder onboarding")

            try:
                await self._store.delete_builder_attempt_by_pending_id(attempt.pending_id)
            except Exception:
                log.warning("builder committed attempt cleanup failed")

            log.info("builder onboarding committed account_id=%s paused=True", account_id)
            return BuilderOnboardingResult(
                account_id=account_id,
                masked_user_address=mask_address(attempt.user_address),
                masked_signer_address=mask_address(attempt.signer_address),
                builder_name=self._config.builder_name,
                max_fee_rate=self._config.max_fee_rate,
                position_mode=bundle.position_mode,
                available_usdt=bundle.available_usdt,
                agent_expires_at_ms=attempt.agent_expires_at_ms,
                paused=True,
            )

    # --- reauthorization (same signer, no rotation) -----------------------------

    async def reauthorize_prepare(self, telegram_user_id: int) -> BuilderPrepareResult:
        """Build a same-signer re-approval payload for the current identity."""
        return await self._reauthorizer.prepare(telegram_user_id)

    async def reauthorize_submit(self, request: BuilderSubmitRequest) -> BuilderReauthorizeResult:
        """Verify a same-signer re-approval and repair the durable proof."""
        return await self._reauthorizer.submit(request)

    # --- internals --------------------------------------------------------------

    def _ephemeral_id(self, attempt: BuilderOnboardingAttempt) -> str:
        return f"{EPHEMERAL_PREFIX}{attempt.pending_id}__"

    async def _open_verify_client(self, attempt: BuilderOnboardingAttempt) -> SignedReadClient:
        ephemeral_id = self._ephemeral_id(attempt)
        identity = TradingIdentity(
            account_id=ephemeral_id,
            user=attempt.user_address,
            signer=attempt.signer_address,
            chain_id=self._config.trading_chain_id,
        )
        identity_provider = EphemeralIdentityProvider(ephemeral_id, identity)
        key_provider = EphemeralKeyProvider(ephemeral_id, attempt.signer_private_key)
        try:
            return await maybe_await(self._client_factory(identity_provider, key_provider))
        except Exception:
            log.warning("builder onboarding client construction failed")
            raise OnboardingError(OnboardingErrorCode.SIGNED_READ_FAILED) from None

    async def _verify_builder(
        self, client: SignedReadClient, attempt: BuilderOnboardingAttempt
    ) -> BuilderAttestation:
        """Confirm the signed Builder proof before any durable commit."""
        ephemeral_id = self._ephemeral_id(attempt)
        try:
            records = await client.builder(ephemeral_id)
        except OnboardingError:
            raise
        except Exception as exc:
            code = getattr(exc, "code", None)
            log.warning("builder verify failed class=%s", type(exc).__name__)
            raise OnboardingError(
                OnboardingErrorCode.SIGNED_READ_FAILED,
                exchange_code=code if isinstance(code, int) else None,
            ) from None
        record = validate_builder_record(
            records,
            user_address=attempt.user_address,
            builder_address=self._config.builder_address,
            max_fee_rate=self._config.max_fee_rate,
        )
        builder_address = normalize_address(str(record.builder_address))
        builder_name = (
            record.builder_name.strip()
            if isinstance(record.builder_name, str) and record.builder_name.strip()
            else self._config.builder_name
        )
        return BuilderAttestation(
            builder_address=builder_address,
            builder_name=builder_name,
            max_fee_rate=str(record.max_fee_rate),
            agent_expires_at_ms=attempt.agent_expires_at_ms,
            verified_at_ms=self._clock_ms(),
        )


__all__ = [
    "BuilderOnboardingService",
    "EPHEMERAL_PREFIX",
    "REAUTH_PENDING_PREFIX",
    "datetime_from_ms",
    "validate_builder_record",
]
