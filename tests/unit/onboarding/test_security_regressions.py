"""Regression tests for SEC-03 (mainnet asterChain) and SEC-09 (config-drift invalidation)."""

from __future__ import annotations

import pytest
from eth_account import Account

from copytradeaster.aster.network_profile import AsterNetworkProfile
from copytradeaster.onboarding.builder import BuilderOnboardingService
from copytradeaster.onboarding.errors import OnboardingError, OnboardingErrorCode
from copytradeaster.onboarding.models import (
    BuilderOnboardingConfig,
    BuilderPrepareRequest,
    ReauthorizeContext,
)
from copytradeaster.storage.repositories import BuilderOnboardingAttempt

BUILDER_A = "0x2576e9E40A9280721CC15c57BA2F2E1C1c536EF8"
BUILDER_B = "0x1111111111111111111111111111111111111111"
USER = Account.create().address
SIGNER = Account.create()
NOW_MS = 1_700_000_000_000


class _MemoryStore:
    def __init__(self, *, reauth_ctx: ReauthorizeContext | None = None) -> None:
        self.attempt: BuilderOnboardingAttempt | None = None
        self.reauth_ctx = reauth_ctx
        self.deleted = 0

    async def find_identity_conflict(self, _uid: int, _addr: str) -> str | None:
        return None

    async def cleanup_expired_prepared_attempts(self, _now_ms: int) -> int:
        return 0

    async def get_builder_attempt(self, _uid: int) -> BuilderOnboardingAttempt | None:
        return self.attempt

    async def save_builder_attempt(self, attempt: BuilderOnboardingAttempt) -> None:
        self.attempt = attempt

    async def delete_builder_attempt(self, _uid: int) -> None:
        self.deleted += 1
        self.attempt = None

    async def get_reauthorize_context(self, _uid: int) -> ReauthorizeContext | None:
        return self.reauth_ctx


def _service(
    config: BuilderOnboardingConfig,
    store: _MemoryStore,
) -> BuilderOnboardingService:
    return BuilderOnboardingService(
        http=None,
        limiter=None,
        client_factory=lambda _id, _k: None,  # type: ignore[arg-type,return-value]
        store=store,  # type: ignore[arg-type]
        config=config,
        clock_ms=lambda: NOW_MS,
        signer_factory=lambda: (SIGNER.address, "0x" + SIGNER.key.hex()),
    )


class TestSec03MainnetAsterChain:
    async def test_mainnet_profile_propagates_aster_chain_into_eip712(self):
        cfg = BuilderOnboardingConfig.from_profile(
            AsterNetworkProfile.mainnet(),
            builder_address=BUILDER_A,
            builder_name="copytradeaster",
            max_fee_rate="0.0001",
        )
        assert cfg.aster_chain == "Mainnet"
        store = _MemoryStore()
        res = await _service(cfg, store).prepare(
            BuilderPrepareRequest(telegram_user_id=7, user_address=USER)
        )
        assert res.eip712["message"]["AsterChain"] == "Mainnet"

    async def test_mismatched_aster_chain_for_mainnet_url_fails_closed(self):
        cfg = BuilderOnboardingConfig(
            base_url="https://fapi.asterdex.com",
            trading_chain_id=1666,
            aster_chain="Testnet",
            builder_address=BUILDER_A,
        )
        with pytest.raises(OnboardingError) as exc_info:
            await _service(cfg, _MemoryStore()).prepare(
                BuilderPrepareRequest(telegram_user_id=7, user_address=USER)
            )
        assert exc_info.value.code == OnboardingErrorCode.INVALID_CONFIG


class TestSec09ConfigDriftAndDtoConsistency:
    async def test_prepare_invalidates_cached_prepared_attempt_on_config_drift(self):
        store = _MemoryStore()
        cfg1 = BuilderOnboardingConfig(
            builder_address=BUILDER_A, builder_name="v1", max_fee_rate="0.0001"
        )
        res1 = await _service(cfg1, store).prepare(
            BuilderPrepareRequest(telegram_user_id=42, user_address=USER)
        )
        cfg2 = BuilderOnboardingConfig(
            builder_address=BUILDER_B, builder_name="v2", max_fee_rate="0.0002"
        )
        res2 = await _service(cfg2, store).prepare(
            BuilderPrepareRequest(telegram_user_id=42, user_address=USER)
        )
        assert store.deleted == 1
        assert res2.pending_id != res1.pending_id
        assert res2.builder_name == "v2"
        assert res2.max_fee_rate == "0.0002"
        assert res2.eip712["message"]["Builder"] == BUILDER_B
        assert res2.eip712["message"]["MaxFeeRate"] == "0.0002"

    async def test_in_flight_approval_sent_dto_matches_stored_params_not_drifted_config(self):
        store = _MemoryStore()
        cfg1 = BuilderOnboardingConfig(
            builder_address=BUILDER_A, builder_name="orig", max_fee_rate="0.0001"
        )
        res1 = await _service(cfg1, store).prepare(
            BuilderPrepareRequest(telegram_user_id=42, user_address=USER)
        )
        assert store.attempt is not None
        store.attempt.state = "APPROVAL_SENT"

        # Operator changes config while APPROVAL_SENT is in-flight: DTO MUST still
        # describe the exact signed params so UI and EIP-712 never diverge.
        cfg_drifted = BuilderOnboardingConfig(
            builder_address=BUILDER_B, builder_name="drifted", max_fee_rate="0.0005"
        )
        res2 = await _service(cfg_drifted, store).prepare(
            BuilderPrepareRequest(telegram_user_id=42, user_address=USER)
        )
        assert res2.pending_id == res1.pending_id
        assert res2.builder_name == "orig"
        assert res2.max_fee_rate == "0.0001"
        assert res2.eip712["message"]["BuilderName"] == "orig"
        assert res2.eip712["message"]["MaxFeeRate"] == "0.0001"

    async def test_reauthorize_prepare_invalidates_on_config_drift(self):
        ctx = ReauthorizeContext(
            account_id="tg-42",
            user_address=USER,
            signer_address=SIGNER.address,
        )
        store = _MemoryStore(reauth_ctx=ctx)
        cfg1 = BuilderOnboardingConfig(
            builder_address=BUILDER_A, builder_name="v1", max_fee_rate="0.0001"
        )
        res1 = await _service(cfg1, store).reauthorize_prepare(42)
        cfg2 = BuilderOnboardingConfig(
            builder_address=BUILDER_A, builder_name="v1", max_fee_rate="0.0002"
        )
        res2 = await _service(cfg2, store).reauthorize_prepare(42)
        assert store.deleted == 1
        assert res2.pending_id != res1.pending_id
        assert res2.max_fee_rate == "0.0002"
