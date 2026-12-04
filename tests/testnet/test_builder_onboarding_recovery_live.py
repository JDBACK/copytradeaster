"""Signed testnet live suite: Builder onboarding lifecycle & recovery (L1-L4)."""

from __future__ import annotations

import asyncio
from pathlib import Path
from types import SimpleNamespace

import httpx
import pytest

from copytradeaster.application.adapters import (
    AppStage2RuntimeAdapter,
    BuilderOnboardingAdapter,
    SqliteOnboardingStore,
)
from copytradeaster.application.models import MiniAppAccessState, MiniAppConnectionState
from copytradeaster.application.service import UserApplicationService
from copytradeaster.aster.rate_limits import RateLimits
from copytradeaster.aster.trading_api import AsterClient
from copytradeaster.config import Settings
from copytradeaster.credentials.service import SqliteCredentials
from copytradeaster.domain.models import TradingIdentity
from copytradeaster.onboarding.builder import BuilderOnboardingService
from copytradeaster.onboarding.errors import OnboardingError, OnboardingErrorCode
from copytradeaster.onboarding.models import (
    BuilderOnboardingConfig,
    BuilderPrepareRequest,
    BuilderSubmitRequest,
)
from copytradeaster.storage.database import Database
from copytradeaster.storage.repositories import NonceStore, SettingsRepo, TelegramUserRepo
from copytradeaster.trading.coordinator import FollowerRuntime
from copytradeaster.trading.registry import FollowerRegistry
from tests.testnet.support.builder_live import (
    ensure_testnet_guard,
    get_live_account_state,
    load_api_wallet_section,
    load_wallet_section,
)
from tests.testnet.test_live_account_builder_acceptance import _sign_eip712

pytestmark = pytest.mark.testnet

USER_TG_ID = 777_000_102
USER_SECTION = "copyc2"
BUILDER_SECTION = "builder"
_RETRY_CODES = {OnboardingErrorCode.AGENT_NOT_CONFIRMED, OnboardingErrorCode.SIGNED_READ_FAILED}


async def _submit_with_read_retries(
    service: BuilderOnboardingService, tg_id: int, pending_id: str, sig: str
):
    for attempt in range(12):
        try:
            return await service.submit(
                BuilderSubmitRequest(tg_id, pending_id, sig if attempt == 0 else "")
            )
        except OnboardingError as exc:
            if exc.code not in _RETRY_CODES or attempt == 11:
                raise
            await asyncio.sleep(1.5)
    raise AssertionError("unreachable builder live retry state")


async def _prep_and_sign(
    service: BuilderOnboardingService, tg_id: int, user_address: str, user_key: str
) -> tuple[str, str]:
    prepared = await service.prepare(BuilderPrepareRequest(tg_id, user_address))
    assert prepared.pending_id
    return prepared.pending_id, _sign_eip712(prepared.eip712, user_key)


async def _onboarding_env(db: Database, cfg: Settings, http: httpx.AsyncClient, tg_id: int):
    user_address, user_key = load_wallet_section(USER_SECTION)
    builder_address, _ = load_wallet_section(BUILDER_SECTION)
    await db.migrate()
    await TelegramUserRepo(db).upsert(tg_id, tg_id)
    creds = SqliteCredentials(db, cfg.encryption_key_bytes())
    store = SqliteOnboardingStore(db, creds, permission_override=True)
    limiter = RateLimits(2400, 1200, 300)
    bcfg = BuilderOnboardingConfig(
        base_url=cfg.rest_base_url,
        builder_address=builder_address,
        builder_name=cfg.builder_name,
        max_fee_rate=cfg.max_fee_rate,
        require_agent_ip_whitelist=False,
    )

    def factory(ids, keys):
        return AsterClient(http, cfg.rest_base_url, limiter, ids, keys, NonceStore(db))

    return SimpleNamespace(
        user_address=user_address,
        user_key=user_key,
        creds=creds,
        store=store,
        limiter=limiter,
        config=bcfg,
        factory=factory,
    )


class _LoseSuccessfulApproveResponse:
    def __init__(self, inner: httpx.AsyncClient) -> None:
        self._inner = inner
        self.approve_posts = 0

    async def post(self, url: str, *args, **kwargs):
        response = await self._inner.post(url, *args, **kwargs)
        if "/fapi/v3/approveAgent?" not in url:
            return response
        self.approve_posts += 1
        try:
            body = response.json()
        except ValueError:
            return response
        code = int(body.get("code", 0) or 0) if isinstance(body, dict) else 0
        if response.status_code < 400 and code >= 0:
            raise httpx.ReadTimeout(
                "approveAgent response lost after exchange acceptance", request=response.request
            )
        return response

    def __getattr__(self, name: str):
        return getattr(self._inner, name)


@pytest.fixture
def test_settings(tmp_path: Path) -> Settings:
    cfg = Settings(
        db_path=tmp_path / "live_recovery.sqlite3",
        log_path=tmp_path / "live.log",
        builder_name="copytradeaster",
        max_fee_rate="0.0001",
    )
    ensure_testnet_guard(cfg.rest_base_url, 714, cfg.registration_chain_id)
    return cfg


@pytest.fixture
async def http_client():
    async with httpx.AsyncClient(timeout=httpx.Timeout(25.0)) as client:
        yield client


async def test_l1_signed_read_account_state(test_settings, http_client):
    user_address, signer_address, signer_key = load_api_wallet_section(USER_SECTION)
    async with Database(test_settings.db_path) as db:
        await db.migrate()
        identity = TradingIdentity("tg-live-read", user_address, signer_address, chain_id=714)
        state = await get_live_account_state(
            http_client,
            test_settings.rest_base_url,
            identity,
            signer_key,
            NonceStore(db),
            RateLimits(2400, 1200, 300),
            include_agent=False,
        )
    assert {"balances", "positions", "open_orders"} <= set(state)
    assert isinstance(state["dual_side_position"], bool)


async def test_l2_fresh_builder_onboarding_happy_path(test_settings, http_client):
    async with Database(test_settings.db_path) as db:
        env = await _onboarding_env(db, test_settings, http_client, USER_TG_ID)
        activated: list[str] = []
        service = BuilderOnboardingService(
            http_client,
            env.limiter,
            env.factory,
            env.store,
            config=env.config,
            activation=activated.append,
        )
        pending_id, signature = await _prep_and_sign(
            service, USER_TG_ID, env.user_address, env.user_key
        )
        result = await _submit_with_read_retries(service, USER_TG_ID, pending_id, signature)
        assert result.paused is True and result.account_id == f"tg-{USER_TG_ID}"
        assert activated == [f"tg-{USER_TG_ID}"]
        assert await env.store.get_builder_attempt(USER_TG_ID) is None
        cred_row = await db.fetchone(
            "SELECT encrypted FROM credentials WHERE account_id=?", (f"tg-{USER_TG_ID}",)
        )
        assert cred_row is not None
        assert env.user_key.encode() not in bytes(cred_row["encrypted"])
        assert signature.encode() not in bytes(cred_row["encrypted"])


async def test_l3_recovery_after_real_approve_agent_and_local_failure(test_settings, http_client):
    tg_id = USER_TG_ID + 10
    async with Database(test_settings.db_path) as db:
        env = await _onboarding_env(db, test_settings, http_client, tg_id)
        lossy_http = _LoseSuccessfulApproveResponse(http_client)
        service = BuilderOnboardingService(
            lossy_http, env.limiter, env.factory, env.store, config=env.config
        )
        pending_id, signature = await _prep_and_sign(service, tg_id, env.user_address, env.user_key)

        with pytest.raises(OnboardingError) as lost_info:
            await service.submit(BuilderSubmitRequest(tg_id, pending_id, signature))
        if lost_info.value.code is OnboardingErrorCode.AGENT_SUBMIT_FAILED:
            pytest.skip("builder address is not registered in Aster Testnet")
        assert lost_info.value.code is OnboardingErrorCode.APPROVAL_STATUS_UNKNOWN
        assert lossy_http.approve_posts == 1
        pending = await env.store.get_builder_attempt(tg_id)
        assert pending is not None and pending.state == "APPROVAL_SENT"

        restarted = BuilderOnboardingService(
            http_client, env.limiter, env.factory, env.store, config=env.config
        )
        result = await _submit_with_read_retries(restarted, tg_id, pending_id, "")
        assert result.paused is True and lossy_http.approve_posts == 1
        assert await env.store.get_builder_attempt(tg_id) is None


async def test_l4_recovery_after_commit_and_runtime_activation_failure(test_settings, http_client):
    tg_id = USER_TG_ID + 20
    async with Database(test_settings.db_path) as db:
        env = await _onboarding_env(db, test_settings, http_client, tg_id)

        async def fail_activation(_account_id: str) -> None:
            raise RuntimeError("injected runtime publication failure")

        service = BuilderOnboardingService(
            http_client,
            env.limiter,
            env.factory,
            env.store,
            config=env.config,
            activation=fail_activation,
        )
        pending_id, signature = await _prep_and_sign(service, tg_id, env.user_address, env.user_key)
        with pytest.raises(OnboardingError) as activation_info:
            await _submit_with_read_retries(service, tg_id, pending_id, signature)
        assert activation_info.value.code is OnboardingErrorCode.ACTIVATION_FAILED
        committed = await env.store.get_builder_attempt(tg_id)
        assert committed is not None and committed.state == "COMMITTED"

        registry = FollowerRegistry()

        async def _register(account_id: str) -> None:
            await registry.publish_new(
                FollowerRuntime(account_id, object(), None, execution_mode="REAL")
            )

        fake_app = SimpleNamespace(
            db=db,
            cfg=test_settings,
            credentials=env.creds,
            ready=True,
            http=http_client,
            limiter=env.limiter,
            nonces=NonceStore(db),
            settings=SettingsRepo(db),
            follower_registry=registry,
            register_follower=_register,
        )
        app_service = UserApplicationService(
            AppStage2RuntimeAdapter(fake_app),
            admin_ids=[],
            builder_onboarding=BuilderOnboardingAdapter(fake_app, env.store),
        )
        sess = await app_service.miniapp_session(tg_id)
        assert sess.access_state == MiniAppAccessState.APPROVED
        assert sess.connection_state == MiniAppConnectionState.RECOVERY_REQUIRED
        assert sess.account_connected is False

        recovered = await app_service.miniapp_recover_runtime(tg_id)
        assert recovered.connection_state == MiniAppConnectionState.CONNECTED
        assert recovered.account_connected is True
        assert registry.get(f"tg-{tg_id}") is not None
        assert await env.store.get_builder_attempt(tg_id) is None
