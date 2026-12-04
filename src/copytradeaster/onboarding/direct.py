"""Direct V3 onboarding application service (preflight, atomic commit, paused activation)."""

from __future__ import annotations

import time
from collections.abc import Callable
from decimal import Decimal

from eth_account import Account

from copytradeaster.logging_utils import get_logger
from copytradeaster.onboarding import models as m
from copytradeaster.onboarding import providers as prov
from copytradeaster.onboarding import submission as sub
from copytradeaster.onboarding import validation as val
from copytradeaster.onboarding.errors import OnboardingError as _Err
from copytradeaster.onboarding.errors import OnboardingErrorCode as _E
from copytradeaster.onboarding.validation import (
    validate_agent_permissions as validate_agent_permissions,
)

log = get_logger(__name__)
EPHEMERAL_ACCOUNT_ID = "__onboarding_preflight__"


class DirectOnboardingService:
    """Validate and atomically commit one direct Aster follower identity."""

    def __init__(
        self,
        client_factory: prov.OnboardingClientFactory,
        store: prov.OnboardingStore,
        config: m.DirectOnboardingConfig | None = None,
        activation: prov.ActivationCallback | None = None,
        *,
        clock_ms: Callable[[], int] | None = None,
    ) -> None:
        self._client_factory, self._store, self._activation = client_factory, store, activation
        self._config = config or m.DirectOnboardingConfig()
        self._clock_ms = clock_ms or (lambda: time.time_ns() // 1_000_000)

    async def preflight(self, request: m.DirectOnboardingRequest) -> m.DirectPreflightResult:
        """Run local and remote checks without persistence or activation."""
        _, _, user, signer, _ = local = self._validate_local(request)
        v, bundle = await self._prepare(local)
        return m.DirectPreflightResult(m.mask_address(user), m.mask_address(signer), v, bundle)

    async def onboard(self, request: m.DirectOnboardingRequest) -> m.DirectOnboardingResult:
        """Preflight, atomic commit paused, then runtime activation."""
        acct, uid, user, signer, pk = local = self._validate_local(request)
        await val.check_identity_conflict(self._store, uid, user, context="direct onboarding")
        v, bundle = await self._prepare(local)
        try:
            await self._store.commit_onboarding(
                m.OnboardingCommit(acct, uid, user, signer, pk, v, bundle, allow_new_entries=False)
            )
        except Exception:
            log.error("direct onboarding commit failed")
            raise _Err(_E.COMMIT_FAILED) from None
        await sub.activate_account(self._activation, acct, context="direct onboarding")
        return m.DirectOnboardingResult(
            acct,
            m.mask_address(user),
            m.mask_address(signer),
            bundle.position_mode,
            tuple(b.asset for b in bundle.balances),
            sum(pos.position_amt != Decimal(0) for pos in bundle.positions),
            bundle.available_usdt,
            True,
        )

    async def _prepare(
        self, local: tuple[str, int, str, str, str]
    ) -> tuple[m.AgentValidationSnapshot, m.SignedReadBundle]:
        _, _, user, signer, pk = local
        client = await sub.open_ephemeral_client(
            self._client_factory,
            EPHEMERAL_ACCOUNT_ID,
            user,
            signer,
            pk,
            self._config.trading_chain_id,
            "direct onboarding",
        )
        v = await sub.verify_agent_with_client(
            client,
            EPHEMERAL_ACCOUNT_ID,
            signer,
            self._config,
            checked_at_ms=self._clock_ms(),
            context="direct onboarding",
            not_found_code=_E.AGENT_NOT_FOUND,
        )
        bundle = await sub.read_signed_bundle(
            client, EPHEMERAL_ACCOUNT_ID, context="direct onboarding"
        )
        val.validate_signed_bundle(
            bundle, expected_position_mode=self._config.expected_position_mode
        )
        return v, bundle

    def _validate_local(self, request: m.DirectOnboardingRequest) -> tuple[str, int, str, str, str]:
        val.validate_direct_config(self._config)
        if not isinstance(request, m.DirectOnboardingRequest):
            raise _Err(_E.INVALID_INPUT)
        val.validate_telegram_user_id(request.telegram_user_id)
        user, signer = (
            val.normalize_address(request.user_address),
            val.normalize_address(request.declared_signer_address),
        )
        pk = (
            request.signer_private_key.strip()
            if isinstance(request.signer_private_key, str)
            else ""
        )
        if not pk or len(pk) > 132:
            raise _Err(_E.INVALID_INPUT)
        try:
            derived = Account.from_key(pk).address
        except Exception:
            raise _Err(_E.INVALID_INPUT) from None
        if derived.lower() != signer.lower():
            raise _Err(_E.INVALID_INPUT)
        val.validate_master_not_same(user, self._config.master_user_address)
        try:
            acct = m.stable_account_id(request.telegram_user_id)
        except ValueError:
            raise _Err(_E.INVALID_INPUT) from None
        return acct, request.telegram_user_id, user, signer, pk
