"""Bounded live same-signer Builder reauthorization gate on Aster Testnet."""

from __future__ import annotations

import asyncio
import time
from datetime import UTC, datetime
from pathlib import Path

import pytest

from copytradeaster.app import App
from copytradeaster.application.adapters import AppStage2RuntimeAdapter, SqliteOnboardingStore
from copytradeaster.application.models import AccountBuilderState, OnboardingApplicationError
from copytradeaster.application.service import UserApplicationService
from copytradeaster.config import Settings
from copytradeaster.onboarding.builder import BuilderOnboardingService
from copytradeaster.onboarding.errors import OnboardingErrorCode
from copytradeaster.onboarding.models import BuilderPrepareRequest, stable_account_id
from copytradeaster.storage.repositories import SettingsRepo, TelegramUserRepo
from tests.testnet.support.builder_live import load_wallet_section
from tests.testnet.support.live_acceptance import DEFAULT_POLICY
from tests.testnet.support.live_matrix import settings_for
from tests.testnet.test_live_account_builder_acceptance import (
    _make_builder_onboarding,
    _sign_eip712,
    _submit_with_modeset,
)

pytestmark = pytest.mark.testnet

FRESH_TG_ID = 777000006
EXPIRY_SHORT_DAYS = 5
EXPIRY_NORMAL_DAYS = 30
EXPIRY_WARNING_MS = 7 * 24 * 60 * 60 * 1000
_RETRYABLE = {OnboardingErrorCode.AGENT_NOT_CONFIRMED, OnboardingErrorCode.SIGNED_READ_FAILED}


@pytest.fixture
async def live_reauth_stack(tmp_path: Path):
    settings = settings_for(tmp_path, "live-builder-reauth")
    app = App(settings)
    await app.db.connect()
    await app.db.migrate()
    await app.credentials.load()
    srepo = SettingsRepo(app.db)
    await srepo.set_flags(
        {
            "allow_new_entries": "true",
            "emergency_active": "false",
            "ready": "true",
            "heartbeat_at": str(int(time.time() * 1000)),
        }
    )
    await app.leverage.refresh_catalog()
    await TelegramUserRepo(app.db).upsert(FRESH_TG_ID, FRESH_TG_ID)

    store = SqliteOnboardingStore(app.db, app.credentials, TelegramUserRepo(app.db))

    def _runtime_client(account_id: str):
        runtime = app.follower_registry.get(account_id)
        if runtime is None:
            raise KeyError(f"follower runtime {account_id!r} not found")
        return runtime.client

    def make_onboarding(agent_expiry_days: int) -> BuilderOnboardingService:
        return _make_builder_onboarding(
            app, store, expiry_days=agent_expiry_days, runtime_client_factory=_runtime_client
        )

    def make_service(onboarding: BuilderOnboardingService) -> UserApplicationService:
        return UserApplicationService(
            settings=srepo,
            runtime=AppStage2RuntimeAdapter(app),
            admin_ids=(FRESH_TG_ID,),
            builder_onboarding=onboarding,
        )

    try:
        yield {
            "app": app,
            "settings": settings,
            "settings_repo": srepo,
            "store": store,
            "make_onboarding": make_onboarding,
            "make_service": make_service,
        }
    finally:
        await app.http.aclose()
        await app.db.close()


async def _submit_reauth(service, pending_id: str, sig: str) -> object:
    for attempt in range(12):
        try:
            return await service.builder_reauthorize_submit(FRESH_TG_ID, pending_id, sig)
        except OnboardingApplicationError as exc:
            if exc.code not in _RETRYABLE or attempt == 11:
                raise
            await asyncio.sleep(1.5)
    raise AssertionError("unreachable reauth retry")


async def test_live_same_signer_builder_reauthorization(live_reauth_stack):
    app: App = live_reauth_stack["app"]
    settings: Settings = live_reauth_stack["settings"]
    srepo: SettingsRepo = live_reauth_stack["settings_repo"]
    store = live_reauth_stack["store"]
    make_onboarding = live_reauth_stack["make_onboarding"]
    make_service = live_reauth_stack["make_service"]

    fresh_user, fresh_main_key = load_wallet_section("builder-gate")
    stable_id = stable_account_id(FRESH_TG_ID)

    async def assert_paused() -> None:
        policy = await srepo.get_policy(stable_id)
        assert policy is not None and policy.allow_new_entries is False

    onboarding_short = make_onboarding(EXPIRY_SHORT_DAYS)
    service_short = make_service(onboarding_short)
    prepared = await onboarding_short.prepare(BuilderPrepareRequest(FRESH_TG_ID, fresh_user))
    assert prepared.pending_id is not None
    onboarded = await _submit_with_modeset(
        onboarding_short,
        store,
        app,
        FRESH_TG_ID,
        prepared.pending_id,
        _sign_eip712(prepared.eip712, fresh_main_key),
        modeset_aid="gate-reauth-modeset",
    )
    assert onboarded.paused is True

    await app.register_follower(stable_id)
    await srepo.upsert_policy(DEFAULT_POLICY, stable_id)

    dto = await service_short.account_builder(FRESH_TG_ID, refresh=True)
    print(f"LIVE reauth phase0 source={dto.identity_source} state={dto.state.value}")
    assert dto.identity_source == "builder" and dto.state is AccountBuilderState.EXPIRING
    assert dto.max_fee_rate == str(settings.max_fee_rate)
    now_ms = int(datetime.now(UTC).timestamp() * 1000)
    assert dto.agent_expires_at_ms is not None
    assert 0 < dto.agent_expires_at_ms - now_ms <= EXPIRY_WARNING_MS
    signer_before, verified_before = dto.signer_masked, dto.verified_at
    assert signer_before and verified_before
    assert (await service_short.dashboard(FRESH_TG_ID, refresh=False)).builder_verified is False
    assert (await service_short.status(FRESH_TG_ID, refresh=False)).builder_verified is False
    print(f"LIVE reauth phase0 rails=false state={dto.state.value}")

    prep = await service_short.builder_reauthorize_prepare(FRESH_TG_ID)
    assert prep.pending_id is not None and str(prep.pending_id).startswith("reauth-")
    await assert_paused()

    reauth1 = await _submit_reauth(
        service_short, prep.pending_id, _sign_eip712(prep.eip712, fresh_main_key)
    )
    assert reauth1.paused is True and str(reauth1.account_id) == stable_id
    assert reauth1.signer_masked == signer_before

    dto2 = await service_short.account_builder(FRESH_TG_ID, refresh=True)
    print(f"LIVE reauth phase1 state={dto2.state.value}")
    assert dto2.identity_source == "builder" and dto2.state is AccountBuilderState.EXPIRING
    assert dto2.signer_masked == signer_before
    assert dto2.verified_at is not None and dto2.verified_at > verified_before
    await assert_paused()

    follower_runtime = app.follower_registry.get(stable_id)
    assert follower_runtime is not None
    agent = await follower_runtime.client.agent(stable_id)
    own = [
        r
        for r in await follower_runtime.client.builder(stable_id)
        if isinstance(getattr(r, "user_address", None), str)
        and r.user_address.lower() == fresh_user.lower()
    ]
    assert own, "reauthorized Builder proof missing on the exchange"
    assert agent.agent_address and agent.agent_address.lower() != fresh_user.lower()
    assert dto2.max_fee_rate == str(own[0].max_fee_rate) == str(settings.max_fee_rate)
    assert own[0].builder_address is not None
    assert own[0].builder_address.lower() == str(settings.builder_address).lower()
    assert agent.can_read is True and agent.can_perp_trade is True and agent.can_withdraw is False

    service_normal = make_service(make_onboarding(EXPIRY_NORMAL_DAYS))
    prep2 = await service_normal.builder_reauthorize_prepare(FRESH_TG_ID)
    assert prep2.pending_id is not None and str(prep2.pending_id).startswith("reauth-")
    reauth2 = await _submit_reauth(
        service_normal, prep2.pending_id, _sign_eip712(prep2.eip712, fresh_main_key)
    )
    assert reauth2.paused is True and reauth2.signer_masked == signer_before

    dto3 = await service_normal.account_builder(FRESH_TG_ID, refresh=True)
    print(f"LIVE reauth phase2 state={dto3.state.value}")
    assert dto3.identity_source == "builder" and dto3.state is AccountBuilderState.VERIFIED
    assert dto3.remediation is None and dto3.signer_masked == signer_before
    assert dto3.verified_at is not None and dto3.verified_at > dto2.verified_at
    assert dto3.agent_expires_at_ms is not None
    assert dto3.agent_expires_at_ms - now_ms > EXPIRY_WARNING_MS
    assert (await service_normal.dashboard(FRESH_TG_ID, refresh=True)).builder_verified is True
    assert (await service_normal.status(FRESH_TG_ID, refresh=True)).builder_verified is True
    await assert_paused()

    agent2 = await follower_runtime.client.agent(stable_id)
    assert agent2.agent_address is not None
    assert agent2.agent_address.lower() == agent.agent_address.lower()
    assert await follower_runtime.client.open_orders(stable_id) == []
    print(f"LIVE reauthorized same-signer paused state={dto3.state.value} rails=true orders=0")
