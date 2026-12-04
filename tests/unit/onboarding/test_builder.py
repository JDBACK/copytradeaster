from __future__ import annotations

from typing import Any

import httpx
import pytest

from copytradeaster.aster.signing import eip712_json_payload, recover_registration
from copytradeaster.aster.trading_api import AsterError
from copytradeaster.onboarding.builder import EPHEMERAL_PREFIX
from copytradeaster.onboarding.errors import OnboardingError
from copytradeaster.onboarding.errors import OnboardingErrorCode as Code
from copytradeaster.onboarding.models import BuilderPrepareRequest, BuilderSubmitRequest
from tests.support.factories import (
    TEST_KEY,
    TEST_NOW_MS,
    TEST_SIGNER_ADDR,
    make_builder_dto,
    make_position,
)
from tests.support.fakes import FakeBuilderClient, FakeHTTP, FakeResponse
from tests.unit.onboarding.conftest import (
    BASE,
    BUILDER,
    OTHER_WALLET,
    USER_ADDRESS,
    USER_WALLET,
    CountingBuilderStore,
    make_builder_config,
    make_builder_service,
    sign_approve_agent,
)


def _sub(prepared: Any, wallet: Any = USER_WALLET, uid: int = 101) -> BuilderSubmitRequest:
    sig = "" if wallet is None else sign_approve_agent(prepared.eip712, wallet)
    return BuilderSubmitRequest(uid, prepared.pending_id, sig)


async def test_eip712_json_payload_matches_backend_recovery():
    params = {
        "agentName": "copytradeaster",
        "agentAddress": TEST_SIGNER_ADDR,
        "expired": 1867945395040,
        "canSpotTrade": False,
        "canPerpTrade": True,
        "canWithdraw": False,
        "builder": BUILDER,
        "maxFeeRate": "0.0001",
        "builderName": "copytradeaster",
        "asterChain": "Testnet",
        "user": USER_ADDRESS,
        "nonce": 1756460000000000,
    }
    sig = sign_approve_agent(eip712_json_payload(params, "ApproveAgent", 56), USER_WALLET)
    assert (
        recover_registration(params, sig, "ApproveAgent", chain_id=56).lower()
        == USER_ADDRESS.lower()
    )


async def test_prepare_returns_review_payload_and_masks_secrets():
    service, *_ = make_builder_service()
    res = await service.prepare(BuilderPrepareRequest(101, USER_ADDRESS))
    assert res.pending_id
    assert res.masked_user_address == f"{USER_ADDRESS[:6]}…{USER_ADDRESS[-4:]}"
    assert res.masked_signer_address == f"{TEST_SIGNER_ADDR[:6]}…{TEST_SIGNER_ADDR[-4:]}"
    assert res.builder_masked == f"{BUILDER[:6]}…{BUILDER[-4:]}"
    assert (res.builder_name, res.max_fee_rate, res.signature_plan) == (
        "copytradeaster",
        "0.0001",
        "combined_approve_agent",
    )
    assert res.can_perp_trade is True and res.can_withdraw is False
    assert res.agent_expires_at_ms == TEST_NOW_MS + 30 * 86_400_000
    assert res.approval_expires_at_ms == TEST_NOW_MS + 600_000
    msg = res.eip712["message"]
    assert res.eip712["primaryType"] == "ApproveAgent" and res.eip712["domain"]["chainId"] == 56
    assert (msg["AgentAddress"], msg["Builder"], msg["User"]) == (
        TEST_SIGNER_ADDR,
        BUILDER,
        USER_ADDRESS,
    )
    assert msg["CanPerpTrade"] is True and msg["CanWithdraw"] is False and "IpWhitelist" not in msg


@pytest.mark.parametrize(
    ("kw", "expected"),
    [
        pytest.param(
            {"config": make_builder_config(builder_address="")},
            Code.BUILDER_CONFIG_MISSING,
            id="missing_builder",
        ),
        pytest.param(
            {"config": make_builder_config(base_url="https://fapi.asterdex.com")},
            Code.TESTNET_REQUIRED,
            id="non_testnet",
        ),
        pytest.param(
            {"store": CountingBuilderStore(conflict="owner")},
            Code.OWNER_CONFLICT,
            id="owner_conflict",
        ),
        pytest.param(
            {"config": make_builder_config(master_user_address=USER_ADDRESS)},
            Code.MASTER_ADDRESS,
            id="master_address",
        ),
    ],
)
async def test_prepare_rejects_invalid_state(kw: dict[str, Any], expected: Code):
    service, *_ = make_builder_service(**kw)
    with pytest.raises(OnboardingError) as exc:
        await service.prepare(BuilderPrepareRequest(101, USER_ADDRESS))
    assert exc.value.code is expected


async def test_prepare_resumes_unexpired_pending():
    service, *_ = make_builder_service()
    first = await service.prepare(BuilderPrepareRequest(101, USER_ADDRESS))
    second = await service.prepare(BuilderPrepareRequest(101, USER_ADDRESS))
    assert first.pending_id == second.pending_id and first.eip712 == second.eip712


async def test_new_user_address_invalidates_previous_pending():
    service, *_ = make_builder_service()
    first = await service.prepare(BuilderPrepareRequest(101, USER_ADDRESS))
    second = await service.prepare(BuilderPrepareRequest(101, OTHER_WALLET.address))
    assert first.pending_id != second.pending_id
    with pytest.raises(OnboardingError) as exc:
        await service.submit(
            BuilderSubmitRequest(
                101, first.pending_id, sign_approve_agent(second.eip712, OTHER_WALLET)
            )
        )
    assert exc.value.code is Code.APPROVAL_UNKNOWN


async def test_submit_end_to_end_commits_paused():
    activated: list[str] = []
    service, store, client, http, _ = make_builder_service(activation=activated.append)
    prepared = await service.prepare(BuilderPrepareRequest(101, USER_ADDRESS))
    res = await service.submit(_sub(prepared))

    assert (res.account_id, res.paused, res.builder_name, res.position_mode) == (
        "tg-101",
        True,
        "copytradeaster",
        "ONE_WAY",
    )
    assert res.masked_user_address == prepared.masked_user_address
    assert res.masked_signer_address == f"{TEST_SIGNER_ADDR[:6]}…{TEST_SIGNER_ADDR[-4:]}"
    assert res.available_usdt == 1000 and activated == ["tg-101"]

    (commit,) = store.commits
    assert commit.account_id == "tg-101" and commit.allow_new_entries is False
    assert commit.validation.can_perp_trade is True and commit.validation.can_withdraw is False

    (url,) = http.posted_urls
    assert url.startswith(f"{BASE}/fapi/v3/approveAgent?") and TEST_KEY not in url
    for part in (
        f"user={USER_ADDRESS}",
        f"builder={BUILDER}",
        "maxFeeRate=0.0001",
        "signatureChainId=56",
        "signature=",
    ):
        assert part in url
    assert client.seen_ids and client.seen_ids[0].startswith(EPHEMERAL_PREFIX)


@pytest.mark.parametrize(
    ("case", "expected", "exchange_code", "posts"),
    [
        pytest.param("other_wallet", Code.SIGNATURE_MISMATCH, None, 0, id="other_wallet"),
        pytest.param("expired", Code.APPROVAL_EXPIRED, None, 0, id="expired"),
        pytest.param("exchange_failure", Code.AGENT_SUBMIT_FAILED, -1102, 1, id="exchange_fail"),
        pytest.param(
            "agent_not_confirmed", Code.AGENT_NOT_CONFIRMED, -2015, 1, id="agent_not_confirmed"
        ),
        pytest.param("non_flat", Code.ACCOUNT_NOT_FLAT, None, 1, id="non_flat"),
        pytest.param("commit_error", Code.COMMIT_FAILED, None, 1, id="commit_error"),
    ],
)
async def test_submit_rejections(case: str, expected: Code, exchange_code: int | None, posts: int):
    http = (
        FakeHTTP(FakeResponse(400, {"code": -1102, "msg": "nonce"}))
        if case == "exchange_failure"
        else FakeHTTP()
    )
    store = CountingBuilderStore(commit_error=(case == "commit_error"))
    client = FakeBuilderClient(require_ephemeral_prefix=True)
    client.builder_records = [make_builder_dto(userAddress=USER_ADDRESS, builderAddress=BUILDER)]
    if case == "agent_not_confirmed":
        client.agent_record = AsterError(-2015, "agent not found")
    if case == "non_flat":
        client.positions = [make_position(qty="0.5", entry_price="65000")]

    service, store, _, http, clock = make_builder_service(store=store, client=client, http=http)
    prepared = await service.prepare(BuilderPrepareRequest(101, USER_ADDRESS))
    if case == "expired":
        clock["ms"] += 601_000
    wallet = OTHER_WALLET if case == "other_wallet" else USER_WALLET
    with pytest.raises(OnboardingError) as exc:
        await service.submit(_sub(prepared, wallet))
    assert exc.value.code is expected
    if exchange_code is not None:
        assert exc.value.exchange_code == exchange_code
    assert store.commits == [] and len(http.posted_urls) == posts


async def test_activation_failure_keeps_durable_commit():
    async def broken(_aid: str) -> None:
        raise RuntimeError("runtime down")

    service, store, *_ = make_builder_service(activation=broken)
    prepared = await service.prepare(BuilderPrepareRequest(101, USER_ADDRESS))
    with pytest.raises(OnboardingError) as exc:
        await service.submit(_sub(prepared))
    assert exc.value.code is Code.ACTIVATION_FAILED and len(store.commits) == 1
    att = await store.get_builder_attempt(101)
    assert att is not None and att.state == "COMMITTED"


async def test_pending_repr_and_submit_request_never_leak_key_material():
    service, *_ = make_builder_service()
    prepared = await service.prepare(BuilderPrepareRequest(101, USER_ADDRESS))
    submit = BuilderSubmitRequest(101, prepared.pending_id, "0xdeadbeef" * 8)
    assert TEST_KEY not in f"{prepared!r} {submit!r}" and "<redacted>" in f"{submit!r}"


async def test_submit_preflight_block_keeps_approved_for_retry():
    service, store, client, http, _ = make_builder_service()
    client.positions = [make_position(qty="0.5", entry_price="65000")]
    prepared = await service.prepare(BuilderPrepareRequest(101, USER_ADDRESS))
    with pytest.raises(OnboardingError) as exc:
        await service.submit(_sub(prepared))
    assert exc.value.code is Code.ACCOUNT_NOT_FLAT
    att = await store.get_builder_attempt(101)
    assert att is not None and (att.state, att.last_error_code) == ("APPROVED", "account_not_flat")
    assert len(http.posted_urls) == 1

    client.positions = [make_position()]
    res = await service.submit(_sub(prepared, None))
    assert res.account_id == "tg-101" and res.paused is True
    assert await store.get_builder_attempt(101) is None


async def test_submit_recovery_after_remote_post_timeout():
    http = FakeHTTP(error=httpx.ReadTimeout("lost approveAgent response"))
    service, store, client, http, clock = make_builder_service(http=http)
    prepared = await service.prepare(BuilderPrepareRequest(101, USER_ADDRESS))
    with pytest.raises(OnboardingError) as exc:
        await service.submit(_sub(prepared))
    assert exc.value.code is Code.APPROVAL_STATUS_UNKNOWN
    att = await store.get_builder_attempt(101)
    assert att is not None and (att.state, att.last_error_code) == ("APPROVAL_SENT", "-1006")

    http.error = None
    service, *_ = make_builder_service(client=client, store=store, http=http, clock=clock)
    res = await service.submit(_sub(prepared, None))
    assert res.account_id == "tg-101" and len(http.posted_urls) == 1 and len(store.commits) == 1
    assert await store.get_builder_attempt(101) is None


async def test_unknown_approval_log_omits_transport_payload(caplog):
    secret = "signature-or-response-secret"
    service, *_ = make_builder_service(http=FakeHTTP(error=httpx.ReadTimeout(secret)))
    prepared = await service.prepare(BuilderPrepareRequest(101, USER_ADDRESS))
    with caplog.at_level("WARNING"), pytest.raises(OnboardingError):
        await service.submit(_sub(prepared))
    msgs = "\n".join(r.getMessage() for r in caplog.records)
    assert "outcome unknown" in msgs and secret not in msgs


async def test_submit_unknown_agent_read_keeps_approval_sent():
    service, store, client, *_ = make_builder_service()
    client.agent_record = AsterError(-1000, "unknown exchange outcome")
    prepared = await service.prepare(BuilderPrepareRequest(101, USER_ADDRESS))
    assert await store.get_builder_attempt(101) is not None
    await store.update_builder_attempt_state(prepared.pending_id, "APPROVAL_SENT")
    with pytest.raises(OnboardingError) as exc:
        await service.submit(_sub(prepared, None))
    assert exc.value.code is Code.SIGNED_READ_FAILED and exc.value.exchange_code == -1000
    reloaded = await store.get_builder_attempt(101)
    assert reloaded is not None and reloaded.state == "APPROVAL_SENT"


async def test_submit_recovery_waits_until_deadline_before_allowing_resign():
    service, store, client, _, clock = make_builder_service()
    client.agent_record = AsterError(-2015, "agent not found")
    prepared = await service.prepare(BuilderPrepareRequest(101, USER_ADDRESS))
    att = await store.get_builder_attempt(101)
    assert att is not None
    att.state = "APPROVAL_SENT"

    with pytest.raises(OnboardingError) as exc:
        await service.submit(_sub(prepared, None))
    assert exc.value.code is Code.AGENT_NOT_CONFIRMED
    reloaded = await store.get_builder_attempt(101)
    assert reloaded is not None and reloaded.state == "APPROVAL_SENT"

    clock["ms"] += 601_000
    with pytest.raises(OnboardingError) as exp:
        await service.submit(_sub(prepared, None))
    assert exp.value.code is Code.AGENT_NOT_CONFIRMED
    reloaded = await store.get_builder_attempt(101)
    assert reloaded is not None and reloaded.state == "PREPARED"


async def test_prepare_lazy_cleanups_expired_attempts():
    service, store, _, _, clock = make_builder_service()
    await service.prepare(BuilderPrepareRequest(101, USER_ADDRESS))
    assert await store.get_builder_attempt(101) is not None
    clock["ms"] += 700_000
    await service.prepare(BuilderPrepareRequest(102, USER_ADDRESS))
    assert await store.get_builder_attempt(101) is None
    assert await store.get_builder_attempt(102) is not None
