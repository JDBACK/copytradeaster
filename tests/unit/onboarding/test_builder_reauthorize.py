from __future__ import annotations

import pytest

from copytradeaster.aster.trading_api import AsterError
from copytradeaster.onboarding.builder import REAUTH_PENDING_PREFIX
from copytradeaster.onboarding.errors import OnboardingError
from copytradeaster.onboarding.errors import OnboardingErrorCode as Code
from copytradeaster.onboarding.models import BuilderSubmitRequest
from tests.support.factories import TEST_KEY, TEST_NOW_MS, TEST_SIGNER_ADDR
from tests.unit.onboarding.conftest import (
    ACCOUNT_ID,
    BUILDER,
    OTHER_WALLET,
    USER_ADDRESS,
    USER_WALLET,
    CountingBuilderStore,
    make_builder_service,
    make_reauth_ctx,
    sign_approve_agent,
)


def _env():
    signer_calls: list[int] = []

    def _signer():
        signer_calls.append(1)
        return TEST_SIGNER_ADDR, TEST_KEY

    store = CountingBuilderStore(forbid_commit_onboarding=True, reauth_ctx=make_reauth_ctx())
    svc, store, client, _, clock = make_builder_service(
        store=store,
        signer_factory=_signer,
        require_ephemeral_prefix=False,
        with_runtime_client=True,
    )
    return svc, store, client, clock, signer_calls


async def test_prepare_unavailable_without_context():
    service, store, *_ = _env()
    store.ctx = None
    with pytest.raises(OnboardingError) as exc:
        await service.reauthorize_prepare(7)
    assert exc.value.code is Code.REAUTHORIZE_UNAVAILABLE


async def test_prepare_reuses_current_signer_without_rotation():
    service, _, _, _, signer_calls = _env()
    result = await service.reauthorize_prepare(7)
    assert result.pending_id.startswith(REAUTH_PENDING_PREFIX) and signer_calls == []
    msg = result.eip712["message"]
    assert (msg["AgentAddress"], msg["User"], msg["Builder"]) == (
        TEST_SIGNER_ADDR,
        USER_ADDRESS,
        BUILDER,
    )


async def test_submit_success_repairs_proof_paused():
    service, store, *_ = _env()
    prepared = await service.reauthorize_prepare(7)
    res = await service.reauthorize_submit(
        BuilderSubmitRequest(
            7, prepared.pending_id, sign_approve_agent(prepared.eip712, USER_WALLET)
        )
    )
    assert (res.account_id, res.paused, res.max_fee_rate) == (ACCOUNT_ID, True, "0.0001")
    (commit,) = store.commits
    assert commit["account_id"] == ACCOUNT_ID
    assert commit["validation"].signer_address == TEST_SIGNER_ADDR
    assert commit["builder_address"].lower() == BUILDER.lower()


@pytest.mark.parametrize(
    ("case", "expected"),
    [
        pytest.param("foreign_wallet", Code.SIGNATURE_MISMATCH, id="foreign_wallet"),
        pytest.param("expired", Code.APPROVAL_EXPIRED, id="expired"),
        pytest.param("initial_pending_id", Code.APPROVAL_UNKNOWN, id="initial_id"),
        pytest.param("identity_change", Code.IDENTITY_CHANGED, id="identity_change"),
        pytest.param("agent_gone", Code.AGENT_NOT_CONFIRMED, id="agent_gone"),
        pytest.param("builder_read_failure", Code.SIGNED_READ_FAILED, id="builder_read_fail"),
    ],
)
async def test_submit_rejections(case: str, expected: Code):
    service, store, client, clock, _ = _env()
    if case == "initial_pending_id":
        req = BuilderSubmitRequest(7, "pend-123", "0x" + "ab" * 65)
    else:
        prepared = await service.reauthorize_prepare(7)
        if case == "expired":
            clock["ms"] = TEST_NOW_MS + 601_000
        elif case == "identity_change":
            store.ctx = make_reauth_ctx(signer="0x" + "44" * 20)
        elif case == "agent_gone":
            client.agent_record = AsterError(-2015, "Invalid API-key, IP, or permissions")
        elif case == "builder_read_failure":
            client.builder_records = AsterError(429, "rate limited")
        wallet = OTHER_WALLET if case == "foreign_wallet" else USER_WALLET
        req = BuilderSubmitRequest(
            7, prepared.pending_id, sign_approve_agent(prepared.eip712, wallet)
        )
    with pytest.raises(OnboardingError) as exc:
        await service.reauthorize_submit(req)
    assert exc.value.code is expected and store.commits == []


async def test_submit_version_change_aborts_without_commit():
    service, store, client, *_ = _env()
    prepared = await service.reauthorize_prepare(7)
    original_builder = client.builder

    async def rotating_builder(account_id: str):
        store.version = "v2"
        return await original_builder(account_id)

    client.builder = rotating_builder
    with pytest.raises(OnboardingError) as exc:
        await service.reauthorize_submit(
            BuilderSubmitRequest(
                7, prepared.pending_id, sign_approve_agent(prepared.eip712, USER_WALLET)
            )
        )
    assert exc.value.code is Code.IDENTITY_CHANGED and store.commits == []


async def test_prepare_same_target_returns_existing_attempt():
    service, store, *_ = _env()
    first = await service.reauthorize_prepare(7)
    second = await service.reauthorize_prepare(7)
    assert second.pending_id == first.pending_id and len(store.attempts) == 1


async def test_prepare_after_identity_change_replaces_attempt():
    service, store, *_ = _env()
    first = await service.reauthorize_prepare(7)
    store.ctx = make_reauth_ctx(signer="0x" + "44" * 20)
    second = await service.reauthorize_prepare(7)
    assert second.pending_id != first.pending_id
    assert second.eip712["message"]["AgentAddress"] == "0x" + "44" * 20
