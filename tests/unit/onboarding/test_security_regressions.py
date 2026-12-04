from __future__ import annotations

import pytest

from copytradeaster.aster.network_profile import AsterNetworkProfile
from copytradeaster.onboarding.errors import OnboardingError, OnboardingErrorCode
from copytradeaster.onboarding.models import BuilderOnboardingConfig, BuilderPrepareRequest
from tests.support.factories import TEST_BUILDER_ADDR
from tests.unit.onboarding.conftest import (
    BUILDER,
    USER_ADDRESS,
    CountingBuilderStore,
    make_builder_service,
    make_reauth_ctx,
)


def _svc(config: BuilderOnboardingConfig, store: CountingBuilderStore):
    return make_builder_service(config=config, store=store, require_ephemeral_prefix=False)[0]


class TestSec03MainnetAsterChain:
    async def test_mainnet_profile_propagates_aster_chain_into_eip712(self):
        cfg = BuilderOnboardingConfig.from_profile(
            AsterNetworkProfile.mainnet(),
            builder_address=BUILDER,
            builder_name="copytradeaster",
            max_fee_rate="0.0001",
        )
        assert cfg.aster_chain == "Mainnet"
        res = await _svc(cfg, CountingBuilderStore()).prepare(
            BuilderPrepareRequest(7, USER_ADDRESS)
        )
        assert res.eip712["message"]["AsterChain"] == "Mainnet"

    async def test_mismatched_aster_chain_for_mainnet_url_fails_closed(self):
        cfg = BuilderOnboardingConfig(
            base_url="https://fapi.asterdex.com",
            trading_chain_id=1666,
            aster_chain="Testnet",
            builder_address=BUILDER,
        )
        with pytest.raises(OnboardingError) as exc:
            await _svc(cfg, CountingBuilderStore()).prepare(BuilderPrepareRequest(7, USER_ADDRESS))
        assert exc.value.code is OnboardingErrorCode.INVALID_CONFIG


class TestSec09ConfigDriftAndDtoConsistency:
    async def test_prepare_invalidates_cached_prepared_attempt_on_config_drift(self):
        store = CountingBuilderStore()
        cfg1 = BuilderOnboardingConfig(
            builder_address=BUILDER, builder_name="v1", max_fee_rate="0.0001"
        )
        res1 = await _svc(cfg1, store).prepare(BuilderPrepareRequest(42, USER_ADDRESS))
        cfg2 = BuilderOnboardingConfig(
            builder_address=TEST_BUILDER_ADDR, builder_name="v2", max_fee_rate="0.0002"
        )
        res2 = await _svc(cfg2, store).prepare(BuilderPrepareRequest(42, USER_ADDRESS))
        assert store.deleted == 1 and res2.pending_id != res1.pending_id
        assert (res2.builder_name, res2.max_fee_rate) == ("v2", "0.0002")
        assert (res2.eip712["message"]["Builder"], res2.eip712["message"]["MaxFeeRate"]) == (
            TEST_BUILDER_ADDR,
            "0.0002",
        )

    async def test_in_flight_approval_sent_dto_matches_stored_params_not_drifted_config(self):
        store = CountingBuilderStore()
        cfg1 = BuilderOnboardingConfig(
            builder_address=BUILDER, builder_name="orig", max_fee_rate="0.0001"
        )
        res1 = await _svc(cfg1, store).prepare(BuilderPrepareRequest(42, USER_ADDRESS))
        att = await store.get_builder_attempt(42)
        assert att is not None
        att.state = "APPROVAL_SENT"

        cfg2 = BuilderOnboardingConfig(
            builder_address=TEST_BUILDER_ADDR, builder_name="drifted", max_fee_rate="0.0005"
        )
        res2 = await _svc(cfg2, store).prepare(BuilderPrepareRequest(42, USER_ADDRESS))
        assert (res2.pending_id, res2.builder_name, res2.max_fee_rate) == (
            res1.pending_id,
            "orig",
            "0.0001",
        )
        assert (res2.eip712["message"]["BuilderName"], res2.eip712["message"]["MaxFeeRate"]) == (
            "orig",
            "0.0001",
        )

    async def test_reauthorize_prepare_invalidates_on_config_drift(self):
        store = CountingBuilderStore(reauth_ctx=make_reauth_ctx())
        cfg1 = BuilderOnboardingConfig(
            builder_address=BUILDER, builder_name="v1", max_fee_rate="0.0001"
        )
        res1 = await _svc(cfg1, store).reauthorize_prepare(42)
        cfg2 = BuilderOnboardingConfig(
            builder_address=BUILDER, builder_name="v1", max_fee_rate="0.0002"
        )
        res2 = await _svc(cfg2, store).reauthorize_prepare(42)
        assert store.deleted == 1 and res2.pending_id != res1.pending_id
        assert res2.max_fee_rate == "0.0002"
