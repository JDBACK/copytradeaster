"""Targeted read-only and bounded onboarding live gate for P2.6 Account + Builder."""

from __future__ import annotations

import asyncio
import contextlib
import sqlite3
import time
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from datetime import UTC, datetime
from pathlib import Path

import pytest
from aiohttp.test_utils import TestClient, TestServer
from eth_account import Account
from eth_account.messages import encode_typed_data

from copytradeaster.app import App
from copytradeaster.application.adapters import AppStage2RuntimeAdapter, SqliteOnboardingStore
from copytradeaster.application.models import AccountBuilderState, ConfirmationAction
from copytradeaster.application.service import UserApplicationService
from copytradeaster.aster.rate_limits import RateLimits
from copytradeaster.aster.trading_api import AsterClient, AsterError
from copytradeaster.config import Settings
from copytradeaster.domain.models import TradingIdentity
from copytradeaster.miniapp.server import create_miniapp_app
from copytradeaster.onboarding.builder import BuilderOnboardingService
from copytradeaster.onboarding.errors import OnboardingError, OnboardingErrorCode
from copytradeaster.onboarding.models import (
    BuilderOnboardingConfig,
    BuilderPrepareRequest,
    BuilderSubmitRequest,
    stable_account_id,
)
from copytradeaster.onboarding.providers import EphemeralIdentityProvider, EphemeralKeyProvider
from copytradeaster.storage.repositories import (
    AccountRepo,
    NonceStore,
    SettingsRepo,
    TelegramUserRepo,
)
from tests.testnet.support.builder_live import load_wallet_section
from tests.testnet.support.live_acceptance import DEFAULT_POLICY, copy_sqlite
from tests.testnet.support.live_matrix import PROD_DB

pytestmark = pytest.mark.testnet

TEST_USER_ID = 900000002
FOLLOWER_ACCOUNTS = ("copyc1", "copyc2")
_FORBIDDEN = (
    "account_id",
    "user_address",
    "signer_address",
    "builder_address",
    "private_key",
    "signature",
    "nonce",
    "payload",
    "eip712",
    "traceback",
)
_RETRY = {OnboardingErrorCode.AGENT_NOT_CONFIRMED, OnboardingErrorCode.SIGNED_READ_FAILED}


def _sign_eip712(eip712: dict, key: str) -> str:
    typed = encode_typed_data(
        domain_data=eip712["domain"],
        message_types={"ApproveAgent": eip712["types"]["ApproveAgent"]},
        message_data=eip712["message"],
    )
    return Account.sign_message(typed, key).signature.hex()


async def _submit_with_modeset(
    onboarding: BuilderOnboardingService,
    store: SqliteOnboardingStore,
    app: App,
    tg_id: int,
    pending_id: str,
    sig: str,
    *,
    modeset_aid: str = "gate-modeset",
):
    mode_normalized = False
    for attempt in range(12):
        try:
            return await onboarding.submit(
                BuilderSubmitRequest(tg_id, pending_id, "" if attempt else sig)
            )
        except OnboardingError as exc:
            if exc.code is OnboardingErrorCode.POSITION_MODE_MISMATCH and not mode_normalized:
                live_att = await store.get_builder_attempt(tg_id)
                assert live_att is not None and live_att.state == "APPROVED"
                ident = TradingIdentity(
                    modeset_aid, live_att.user_address, live_att.signer_address, 714
                )
                ac = AsterClient(
                    app.http,
                    app.cfg.rest_base_url,
                    RateLimits(10**9, 10**9, 10**9),
                    EphemeralIdentityProvider(modeset_aid, ident),
                    EphemeralKeyProvider(modeset_aid, live_att.signer_private_key),
                    NonceStore(app.db),
                    dry_run=False,
                )
                try:
                    await ac.set_position_mode(modeset_aid, True)
                except AsterError as mode_exc:
                    if mode_exc.code not in (-4046, -4045):
                        raise
                mode_normalized = True
                continue
            if exc.code not in _RETRY or attempt == 11:
                raise
            await asyncio.sleep(1.5)
    raise AssertionError("unreachable onboarding submit retry")


@asynccontextmanager
async def _readonly_stack(
    tmp_path: Path, name: str, follower: str, *, default_uid: int, discover_owner: bool = False
) -> AsyncIterator[dict]:
    if not PROD_DB.exists():
        pytest.skip("need data/copytrade.sqlite3 with imported testnet credentials")
    db_path = tmp_path / f"{name}.sqlite3"
    copy_sqlite(PROD_DB, db_path)
    gate_uid = default_uid
    if discover_owner:
        with contextlib.closing(sqlite3.connect(db_path)) as probe:
            row = probe.execute(
                "SELECT telegram_user_id FROM telegram_users WHERE account_id=?", (follower,)
            ).fetchone()
        if row is not None:
            gate_uid = int(row[0])
    settings = Settings(db_path=db_path, miniapp_dev_unsigned=True, miniapp_dev_user_id=gate_uid)
    if "testnet" not in settings.rest_base_url.lower():
        pytest.fail(f"signed tests are restricted to testnet, got {settings.rest_base_url!r}")

    app = App(settings)
    await app.db.connect()
    await app.db.migrate()
    await app.credentials.load()
    if follower not in app.credentials.account_ids():
        await app.db.close()
        pytest.skip(f"need {follower} imported in wallet.txt")

    identity = app.credentials.identity(follower)
    await app.register_follower(follower)
    await app.leverage.refresh_catalog()

    srepo = SettingsRepo(app.db)
    await srepo.set_flags(
        {
            "allow_new_entries": "true",
            "emergency_active": "false",
            "ready": "true",
            "heartbeat_at": str(int(time.time() * 1000)),
        }
    )
    await srepo.upsert_policy(DEFAULT_POLICY, follower)
    await AccountRepo(app.db).upsert(follower, "follower", follower, identity.user)
    if discover_owner:
        await app.db.execute_write(
            "UPDATE telegram_users SET role='ADMIN', access_enabled=1 WHERE account_id=?",
            (follower,),
        )
    if not discover_owner or gate_uid == default_uid:
        await TelegramUserRepo(app.db).upsert(
            gate_uid, gate_uid, account_id=follower, role="ADMIN", access_enabled=True
        )

    service = UserApplicationService(
        settings=srepo, runtime=AppStage2RuntimeAdapter(app), admin_ids=(gate_uid,)
    )
    http_client = TestClient(TestServer(create_miniapp_app(settings, service)))
    await http_client.start_server()
    try:
        yield {
            "app": app,
            "service": service,
            "http_client": http_client,
            "account_id": follower,
            "user_address": identity.user,
            "signer_address": identity.signer,
            "gate_user_id": gate_uid,
        }
    finally:
        await http_client.close()
        await app.http.aclose()
        await app.db.close()


@pytest.fixture(params=FOLLOWER_ACCOUNTS)
async def live_builder_stack(tmp_path, request):
    follower: str = request.param
    async with _readonly_stack(
        tmp_path,
        f"live-builder-{follower}",
        follower,
        default_uid=TEST_USER_ID,
        discover_owner=True,
    ) as stack:
        yield stack


async def test_live_account_builder_attestation_gate(live_builder_stack):
    service: UserApplicationService = live_builder_stack["service"]
    http_client: TestClient = live_builder_stack["http_client"]
    user_address: str = live_builder_stack["user_address"]
    signer_address: str = live_builder_stack["signer_address"]
    app: App = live_builder_stack["app"]
    account_id: str = live_builder_stack["account_id"]
    gate_uid: int = live_builder_stack["gate_user_id"]
    headers = {"X-Dev-User-Id": str(gate_uid), "Content-Type": "application/json"}

    runtime = app.follower_registry.get(account_id)
    assert runtime is not None
    agent = await runtime.client.agent(account_id)
    builders = await runtime.client.builder(account_id)
    assert agent.agent_address and agent.agent_address.lower() == signer_address.lower()
    assert agent.can_read is True and agent.can_perp_trade is True and agent.can_withdraw is False
    assert int(agent.expired or 0) > int(datetime.now(UTC).timestamp() * 1000)

    own = [
        r
        for r in builders
        if isinstance(getattr(r, "user_address", None), str)
        and r.user_address.lower() == user_address.lower()
    ]
    dto = await service.account_builder(gate_uid, refresh=True)
    print(f"LIVE account={account_id} source={dto.identity_source} state={dto.state.value}")
    assert dto.account_masked and user_address not in dto.account_masked
    assert dto.signer_masked and signer_address not in dto.signer_masked
    if dto.identity_source == "builder":
        assert dto.state is AccountBuilderState.VERIFIED and dto.remediation is None
        assert own, "verified DTO requires a signed Builder proof for this user"
        proof = own[0]
        assert proof.builder_address is not None
        assert proof.builder_address.lower() == str(app.cfg.builder_address or "").lower()
        assert (
            dto.builder_address_masked and proof.builder_address not in dto.builder_address_masked
        )
        assert dto.builder_name == (proof.builder_name or app.cfg.builder_name)
        assert dto.max_fee_rate == str(proof.max_fee_rate) == str(app.cfg.max_fee_rate)
        assert dto.verified_at is not None
        assert 0 <= (datetime.now(UTC) - dto.verified_at).total_seconds() < 180
    else:
        assert dto.identity_source == "direct" and dto.state is AccountBuilderState.NOT_APPLICABLE

    resp = await http_client.post(
        "/miniapp/api/account-builder", headers=headers, json={"refresh": True}
    )
    assert resp.status == 200
    body = await resp.json()
    for field, val in (
        ("identity_source", dto.identity_source),
        ("state", dto.state.value),
        ("account_masked", dto.account_masked),
        ("signer_masked", dto.signer_masked),
        ("builder_address_masked", dto.builder_address_masked),
        ("max_fee_rate", dto.max_fee_rate),
    ):
        assert body[field] == val
    for forbidden in _FORBIDDEN:
        assert forbidden not in body
    fp = str(body)
    assert user_address not in fp and signer_address not in fp

    expect = dto.state is AccountBuilderState.VERIFIED
    assert (await service.dashboard(gate_uid, refresh=False)).builder_verified is expect
    assert (await service.status(gate_uid, refresh=False)).builder_verified is expect


async def test_live_local_disconnect_clears_identity(live_builder_stack):
    service: UserApplicationService = live_builder_stack["service"]
    app: App = live_builder_stack["app"]
    account_id: str = live_builder_stack["account_id"]
    gate_uid: int = live_builder_stack["gate_user_id"]
    if account_id != "copyc2":
        pytest.skip("destructive phase is scoped to the copyc2 e2e account")

    runtime = app.follower_registry.get(account_id)
    assert runtime is not None
    pre_identity = app.credentials.identity(account_id)
    pre_signer_key = app.credentials.private_key(account_id)
    assert all(
        float(p.position_amt or 0) == 0 for p in await runtime.client.position_risk(account_id)
    )
    assert await runtime.client.open_orders(account_id) == []
    pre_agent = await runtime.client.agent(account_id)
    assert pre_agent.agent_address is not None

    conf = await service.begin_confirmation(gate_uid, ConfirmationAction.DISCONNECT)
    assert (await service.confirm_action(gate_uid, conf)).copy_state.value == "empty"
    assert account_id not in app.credentials.account_ids()
    account = await app.db.fetchone("SELECT * FROM accounts WHERE id=?", (account_id,))
    assert account is not None and int(account["enabled"]) == 0
    assert str(account["identity_source"]) == "direct"
    assert account["builder_address"] is None and account["builder_verified_at"] is None
    for table in ("credentials", "agent_validations"):
        assert (
            await app.db.fetchone(f"SELECT * FROM {table} WHERE account_id=?", (account_id,))
            is None
        )

    witness = AsterClient(
        app.http,
        app.cfg.rest_base_url,
        RateLimits(10**9, 10**9, 10**9),
        EphemeralIdentityProvider(account_id, pre_identity),
        EphemeralKeyProvider(account_id, pre_signer_key),
        NonceStore(app.db),
    )
    post_agent = await witness.agent(account_id)
    assert post_agent.agent_address is not None
    assert post_agent.agent_address.lower() == pre_agent.agent_address.lower()


def _make_builder_onboarding(
    app: App,
    store: SqliteOnboardingStore,
    *,
    expiry_days: int | None = None,
    runtime_client_factory=None,
) -> BuilderOnboardingService:
    cfg = app.cfg
    limiter = RateLimits(
        cfg.weight_limit_per_min, cfg.orders_limit_per_min, cfg.orders_limit_per_10s
    )

    def client_factory(identities, keys):
        return AsterClient(
            app.http,
            cfg.rest_base_url,
            limiter,
            identities,
            keys,
            NonceStore(app.db),
            dry_run=False,
        )

    bcfg = BuilderOnboardingConfig.from_profile(
        cfg.network_profile,
        builder_address=cfg.builder_address,
        builder_name=cfg.builder_name,
        max_fee_rate=cfg.max_fee_rate,
        agent_expiry_days=cfg.builder_agent_expiry_days if expiry_days is None else expiry_days,
        approval_ttl_s=cfg.builder_approval_ttl_s,
        require_agent_ip_whitelist=False,
        expected_position_mode=cfg.position_mode,
    )
    return BuilderOnboardingService(
        app.http,
        limiter,
        client_factory,
        store,
        config=bcfg,
        runtime_client_factory=runtime_client_factory,
    )


async def test_live_builder_onboarding_returns_verified_paused(live_builder_stack):
    service: UserApplicationService = live_builder_stack["service"]
    app: App = live_builder_stack["app"]
    gate_uid: int = live_builder_stack["gate_user_id"]
    fresh_tg_id = 777000003
    fresh_user, fresh_main_key = load_wallet_section("builder-gate")
    await TelegramUserRepo(app.db).upsert(fresh_tg_id, fresh_tg_id)

    cfg = app.cfg
    store = SqliteOnboardingStore(app.db, app.credentials, TelegramUserRepo(app.db))
    onboarding = _make_builder_onboarding(app, store)
    prepared = await onboarding.prepare(BuilderPrepareRequest(fresh_tg_id, fresh_user))
    assert prepared.pending_id is not None
    result = await _submit_with_modeset(
        onboarding,
        store,
        app,
        fresh_tg_id,
        prepared.pending_id,
        _sign_eip712(prepared.eip712, Account.from_key(fresh_main_key).key),
    )
    assert result.paused is True

    await app.register_follower(stable_account_id(fresh_tg_id))
    dto = await service.account_builder(fresh_tg_id, refresh=True)
    print(f"LIVE onboarded source={dto.identity_source} state={dto.state.value}")
    assert dto.identity_source == "builder" and dto.state is AccountBuilderState.VERIFIED
    assert dto.remediation is None and dto.max_fee_rate == str(cfg.max_fee_rate)
    assert dto.builder_name == cfg.builder_name and dto.verified_at is not None
    dashboard = await service.dashboard(fresh_tg_id, refresh=False)
    status = await service.status(fresh_tg_id, refresh=False)
    assert dashboard.builder_verified is True and status.builder_verified is True
    assert dashboard.copy_state.value == "paused" and gate_uid != fresh_tg_id
