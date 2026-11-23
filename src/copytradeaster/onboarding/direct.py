"""Direct V3 onboarding application service.

The service is deliberately independent of Telegram and concrete persistence.
It performs all local and signed remote checks before handing one secret-
containing payload to an atomic store protocol.  Runtime activation is called
only after that commit and accounts are always persisted paused.
"""

from __future__ import annotations

import time
from collections.abc import Callable
from decimal import Decimal
from typing import Any
from urllib.parse import urlsplit

from eth_account import Account

from copytradeaster.aster.network_profile import is_official_combination
from copytradeaster.domain.models import TradingIdentity
from copytradeaster.logging_utils import get_logger
from copytradeaster.onboarding.common import (
    activate_account,
    check_identity_conflict,
    normalize_address,
    read_signed_bundle,
    validate_agent_permissions,
    validate_master_not_same,
    validate_signed_bundle,
    validate_telegram_user_id,
    verify_agent_with_client,
)
from copytradeaster.onboarding.errors import OnboardingError, OnboardingErrorCode
from copytradeaster.onboarding.models import (
    AgentValidationSnapshot,
    DirectOnboardingConfig,
    DirectOnboardingRequest,
    DirectOnboardingResult,
    DirectPreflightResult,
    OnboardingCommit,
    SignedReadBundle,
    mask_address,
    stable_account_id,
)
from copytradeaster.onboarding.providers import (
    ActivationCallback,
    EphemeralIdentityProvider,
    EphemeralKeyProvider,
    OnboardingClientFactory,
    OnboardingStore,
    maybe_await,
)

log = get_logger(__name__)

EPHEMERAL_ACCOUNT_ID = "__onboarding_preflight__"
_normalize_address = normalize_address


class _PreparedOnboarding:
    __slots__ = (
        "account_id",
        "telegram_user_id",
        "user_address",
        "signer_address",
        "signer_private_key",
        "validation",
        "read_bundle",
    )

    def __init__(
        self,
        *,
        account_id: str,
        telegram_user_id: int,
        user_address: str,
        signer_address: str,
        signer_private_key: str,
        validation: AgentValidationSnapshot,
        read_bundle: SignedReadBundle,
    ) -> None:
        self.account_id = account_id
        self.telegram_user_id = telegram_user_id
        self.user_address = user_address
        self.signer_address = signer_address
        self.signer_private_key = signer_private_key
        self.validation = validation
        self.read_bundle = read_bundle

    def public_preflight(self) -> DirectPreflightResult:
        return DirectPreflightResult(
            masked_user_address=mask_address(self.user_address),
            masked_signer_address=mask_address(self.signer_address),
            validation=self.validation,
            read_bundle=self.read_bundle,
        )


class DirectOnboardingService:
    """Validate and atomically commit one direct Aster follower identity."""

    def __init__(
        self,
        client_factory: OnboardingClientFactory,
        store: OnboardingStore,
        config: DirectOnboardingConfig | None = None,
        activation: ActivationCallback | None = None,
        *,
        clock_ms: Callable[[], int] | None = None,
    ) -> None:
        self._client_factory = client_factory
        self._store = store
        self._config = config or DirectOnboardingConfig()
        self._activation = activation
        self._clock_ms = clock_ms or (lambda: time.time_ns() // 1_000_000)

    async def preflight(self, request: DirectOnboardingRequest) -> DirectPreflightResult:
        """Run local and remote checks without persistence or activation."""
        prepared = await self._prepare(request)
        return prepared.public_preflight()

    async def onboard(self, request: DirectOnboardingRequest) -> DirectOnboardingResult:
        """Preflight, atomic commit, then paused runtime activation."""
        local = self._validate_local(request)
        await check_identity_conflict(
            self._store,
            local["telegram_user_id"],
            local["user_address"],
            context="direct onboarding",
        )
        prepared = await self._prepare_validated(local)

        payload = OnboardingCommit(
            account_id=prepared.account_id,
            telegram_user_id=prepared.telegram_user_id,
            user_address=prepared.user_address,
            signer_address=prepared.signer_address,
            signer_private_key=prepared.signer_private_key,
            validation=prepared.validation,
            read_bundle=prepared.read_bundle,
            allow_new_entries=False,
        )
        try:
            await self._store.commit_onboarding(payload)
        except Exception:
            log.error("direct onboarding commit failed")
            raise OnboardingError(OnboardingErrorCode.COMMIT_FAILED) from None
        account_id = prepared.account_id

        await activate_account(self._activation, account_id, context="direct onboarding")

        return DirectOnboardingResult(
            account_id=account_id,
            masked_user_address=mask_address(prepared.user_address),
            masked_signer_address=mask_address(prepared.signer_address),
            position_mode=prepared.read_bundle.position_mode,
            balance_assets=tuple(balance.asset for balance in prepared.read_bundle.balances),
            position_count=sum(
                position.position_amt != Decimal(0) for position in prepared.read_bundle.positions
            ),
            available_usdt=prepared.read_bundle.available_usdt,
            paused=True,
        )

    async def _prepare(self, request: DirectOnboardingRequest) -> _PreparedOnboarding:
        local = self._validate_local(request)
        return await self._prepare_validated(local)

    async def _prepare_validated(self, local: dict[str, Any]) -> _PreparedOnboarding:
        identity = TradingIdentity(
            account_id=EPHEMERAL_ACCOUNT_ID,
            user=local["user_address"],
            signer=local["signer_address"],
            chain_id=self._config.trading_chain_id,
        )
        identity_provider = EphemeralIdentityProvider(EPHEMERAL_ACCOUNT_ID, identity)
        key_provider = EphemeralKeyProvider(EPHEMERAL_ACCOUNT_ID, local["signer_private_key"])
        try:
            client = await maybe_await(self._client_factory(identity_provider, key_provider))
        except Exception:
            log.error("direct onboarding client construction failed")
            raise OnboardingError(OnboardingErrorCode.SIGNED_READ_FAILED) from None

        validation = await verify_agent_with_client(
            client,
            EPHEMERAL_ACCOUNT_ID,
            local["signer_address"],
            self._config,
            checked_at_ms=self._clock_ms(),
            context="direct onboarding",
            not_found_code=OnboardingErrorCode.AGENT_NOT_FOUND,
        )
        bundle = await read_signed_bundle(client, EPHEMERAL_ACCOUNT_ID, context="direct onboarding")
        validate_signed_bundle(bundle, expected_position_mode=self._config.expected_position_mode)

        return _PreparedOnboarding(
            account_id=local["account_id"],
            telegram_user_id=local["telegram_user_id"],
            user_address=local["user_address"],
            signer_address=local["signer_address"],
            signer_private_key=local["signer_private_key"],
            validation=validation,
            read_bundle=bundle,
        )

    def _validate_local(self, request: DirectOnboardingRequest) -> dict[str, Any]:
        self._validate_testnet_url()
        if not isinstance(request, DirectOnboardingRequest):
            raise OnboardingError(OnboardingErrorCode.INVALID_INPUT)
        validate_telegram_user_id(request.telegram_user_id)

        user_address = normalize_address(request.user_address)
        declared_signer = normalize_address(request.declared_signer_address)
        private_key = (
            request.signer_private_key.strip()
            if isinstance(request.signer_private_key, str)
            else ""
        )
        if not private_key or len(private_key) > 132:
            raise OnboardingError(OnboardingErrorCode.INVALID_INPUT)
        try:
            derived_signer = Account.from_key(private_key).address
        except Exception:
            raise OnboardingError(OnboardingErrorCode.INVALID_INPUT) from None
        if derived_signer.lower() != declared_signer.lower():
            raise OnboardingError(OnboardingErrorCode.INVALID_INPUT)

        validate_master_not_same(user_address, self._config.master_user_address)

        try:
            account_id = stable_account_id(request.telegram_user_id)
        except ValueError:
            raise OnboardingError(OnboardingErrorCode.INVALID_INPUT) from None
        return {
            "account_id": account_id,
            "telegram_user_id": request.telegram_user_id,
            "user_address": user_address,
            "signer_address": declared_signer,
            "signer_private_key": private_key,
        }

    def _validate_testnet_url(self) -> None:
        parsed = urlsplit(self._config.base_url)
        if parsed.scheme != "https" or not is_official_combination(
            self._config.base_url, self._config.trading_chain_id
        ):
            raise OnboardingError(OnboardingErrorCode.TESTNET_REQUIRED)
        if self._config.expiry_safety_margin_ms < 0:
            raise OnboardingError(OnboardingErrorCode.INVALID_CONFIG)
        if self._config.expected_position_mode not in {None, "ONE_WAY", "HEDGE"}:
            raise OnboardingError(OnboardingErrorCode.INVALID_CONFIG)


__all__ = [
    "DirectOnboardingService",
    "EPHEMERAL_ACCOUNT_ID",
    "validate_agent_permissions",
]
