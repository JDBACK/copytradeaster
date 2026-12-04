"""P2.6 Account + Builder application regression tests."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from decimal import Decimal
from types import SimpleNamespace
from typing import Any

import pytest

from copytradeaster.application import models as m
from copytradeaster.application.service import UserApplicationService
from copytradeaster.aster.models import BuilderDTO
from copytradeaster.aster.trading_api import AsterError
from copytradeaster.domain.models import RiskPolicy
from copytradeaster.onboarding.errors import OnboardingError, OnboardingErrorCode
from copytradeaster.onboarding.models import BuilderReauthorizeResult
from copytradeaster.storage.database import Database
from copytradeaster.storage.repositories import (
    AccountRepo,
    AgentValidation,
    AgentValidationRepo,
    SettingsRepo,
    TelegramUserRepo,
)
from tests.support import make_agent_validation, make_builder_dto

NOW = datetime(2026, 9, 3, 12, 0, tzinfo=UTC)
NOW_MS, FAR_MS = int(NOW.timestamp() * 1000), 2_000_000_000_000
USER_ADDR, SIGNER_ADDR, NEW_SIGNER = ("0x" + c * 40 for c in "123")
BUILDER_ADDR, OTHER_BUILDER = "0x2576e9E40A9280721CC15c57BA2F2E1C1c536EF8", "0x" + "9" * 40
SIG_HEX = "0x" + "ab" * 65
S, R, M = m.AccountBuilderState, m.AccountBuilderReason, m.AccountBuilderRemediation


def _val(**ov: Any) -> AgentValidation:
    base: dict[str, Any] = {
        "signer": SIGNER_ADDR,
        "expired_ms": FAR_MS,
        "ip_whitelist": "127.0.0.1/32",
        "checked_at": NOW.isoformat(),
    }
    res = make_agent_validation(**(base | ov))
    assert isinstance(res, AgentValidation)
    return res


def _bdto(**ov: Any) -> BuilderDTO:
    return make_builder_dto(**({"userAddress": USER_ADDR, "builderAddress": BUILDER_ADDR} | ov))


def _chk(dto: Any, st: Any, reason: Any = ..., rem: Any = ..., **kw: Any) -> None:
    assert dto.state is st
    if reason is not ...:
        assert dto.reason is reason
    if rem is not ...:
        assert dto.remediation is rem
    for k, v in kw.items():
        assert getattr(dto, k) == v


class FakeBuilderRuntime:
    def __init__(self, db: Database) -> None:
        self.db, self.testnet, self.credentials = db, True, self
        self.cfg = SimpleNamespace(
            builder_address=BUILDER_ADDR, builder_name="copytradeaster", max_fee_rate="0.0001"
        )
        self.signer, self.version, self.versions = SIGNER_ADDR, "v1", []
        self.permission_record: AgentValidation | None = _val()
        self.permission_error: Exception | None = None
        self.builder_records: list[BuilderDTO] | None = [_bdto()]
        self.builder_error: Exception | None = None
        self.rotate_on_read, self.pause_calls, self.pause_error = False, [], None

    def identity(self, _aid: str) -> SimpleNamespace:
        return SimpleNamespace(signer=self.signer)

    async def account_version(self, _aid: str) -> str:
        self.versions.append(self.version)
        return self.version

    async def refresh_agent_permission(self, _aid: str) -> AgentValidation:
        if self.permission_error is not None:
            raise self.permission_error
        assert self.permission_record is not None
        return self.permission_record

    async def refresh_builder_record(self, _aid: str) -> list[BuilderDTO]:
        if self.rotate_on_read:
            self.signer, self.version = NEW_SIGNER, "v2"
        if self.builder_error is not None:
            raise self.builder_error
        assert self.builder_records is not None
        return self.builder_records

    async def is_account_registered(self, _aid: str) -> bool:
        return True

    async def pause_account(self, aid: str) -> None:
        self.pause_calls.append(aid)
        if self.pause_error is not None:
            raise self.pause_error


class FakeBuilderOnboarding:
    def __init__(
        self,
        *,
        prep_err: Exception | None = None,
        sub_err: Exception | None = None,
        sub_aid: str = "tg-7",
        require_paused: FakeBuilderRuntime | None = None,
    ) -> None:
        self.prepare_calls: list[int] = []
        self.submit_calls: list[Any] = []
        self._prep_err, self._sub_err = prep_err, sub_err
        self._sub_aid, self._require_paused = sub_aid, require_paused

    async def reauthorize_prepare(self, uid: int) -> SimpleNamespace:
        if self._require_paused is not None:
            assert self._require_paused.pause_calls == ["tg-7"]
        if self._prep_err is not None:
            raise self._prep_err
        self.prepare_calls.append(uid)
        return SimpleNamespace(
            pending_id="reauth-test-1",
            masked_user_address="0x1111…1111",
            masked_signer_address="0x2222…2222",
            builder_masked="0x2576…6EF8",
            builder_name="copytradeaster",
            max_fee_rate="0.0001",
            signature_plan="combined_approve_agent",
            can_perp_trade=True,
            can_withdraw=False,
            agent_expires_at_ms=FAR_MS,
            approval_expires_at_ms=NOW_MS + 600_000,
            eip712={"domain": {}, "message": {}, "types": {}},
        )

    async def reauthorize_submit(self, req: Any) -> BuilderReauthorizeResult:
        if self._sub_err is not None:
            raise self._sub_err
        self.submit_calls.append(req)
        h = (self._sub_aid, "0x1111…1111", "0x2222…2222", "copytradeaster", "0.0001")
        return BuilderReauthorizeResult(*h, FAR_MS, True)


def _svc(rt: Any, *, moment: datetime = NOW, onboarding: Any = None) -> UserApplicationService:
    return UserApplicationService(
        rt, admin_ids=[100], clock=lambda: moment, builder_onboarding=onboarding, testnet_check=True
    )


@pytest.fixture
async def builder_env(db: Database):
    await AccountRepo(db).upsert("tg-7", "follower", "tg-7", USER_ADDR)
    await TelegramUserRepo(db).upsert(7, 700, account_id="tg-7")
    rt: Any = FakeBuilderRuntime(db)
    return db, rt, _svc(rt)


async def _seed_builder(db: Database, verified_at: datetime = NOW) -> None:
    await AccountRepo(db).set_builder_snapshot(
        "tg-7",
        builder_address=BUILDER_ADDR,
        builder_name="copytradeaster",
        builder_max_fee_rate="0.0001",
        builder_agent_expires_at_ms=FAR_MS,
        builder_verified_at=verified_at.isoformat(),
    )
    await AgentValidationRepo(db).upsert("tg-7", validation=_val())


async def _seed_expiring(db: Database, rt: FakeBuilderRuntime, *, days: int = 3) -> None:
    rt.permission_record = _val(expired_ms=NOW_MS + days * 86_400_000)
    await AgentValidationRepo(db).upsert("tg-7", validation=rt.permission_record)


async def _seed_open_policy(db: Database) -> None:
    await SettingsRepo(db).upsert_policy(RiskPolicy(Decimal("0.01"), 20, Decimal("1")), "tg-7")


async def test_direct_account_is_not_applicable(builder_env) -> None:
    _, _, svc = builder_env
    dto = await svc.account_builder(7, refresh=False)
    _chk(dto, S.NOT_APPLICABLE, R.DIRECT_ACCOUNT, None, identity_source="direct")
    assert dto.builder_address_masked is None and dto.max_fee_rate is None


async def test_refresh_true_on_verified_builder_stores_proof(builder_env) -> None:
    db, _, svc = builder_env
    await _seed_builder(db)
    dto = await svc.account_builder(7, refresh=True)
    _chk(dto, S.VERIFIED, R.NONE, None, identity_source="builder", builder_name="copytradeaster")
    assert dto.builder_address_masked == "0x2576…6EF8" and dto.max_fee_rate == "0.0001"
    assert dto.verified_at == NOW
    snap = await AccountRepo(db).get_builder_snapshot("tg-7")
    assert snap is not None and snap["identity_source"] == "builder"
    assert (
        snap["builder_address"] == BUILDER_ADDR and snap["builder_verified_at"] == NOW.isoformat()
    )


async def test_dto_carries_no_secrets_or_full_addresses(builder_env) -> None:
    _, _, svc = builder_env
    dto = await svc.account_builder(7, refresh=True)
    assert USER_ADDR not in dto.account_masked and SIGNER_ADDR not in (dto.signer_masked or "")
    assert BUILDER_ADDR not in (dto.builder_address_masked or "")
    assert dto.signer_masked == "0x2222…2222"


async def test_expiring_agent_requires_reauthorize(builder_env) -> None:
    db, rt, svc = builder_env
    await _seed_builder(db)
    rt.permission_record = _val(expired_ms=NOW_MS + 3 * 86_400_000)
    _chk(await svc.account_builder(7, refresh=True), S.EXPIRING, R.AGENT_EXPIRING, M.REAUTHORIZE)
    snap = await AccountRepo(db).get_builder_snapshot("tg-7")
    assert snap is not None and snap["identity_source"] == "builder"


@pytest.mark.parametrize(
    ("attr", "err", "check_reason"),
    [
        pytest.param("permission_error", RuntimeError("SECRET-BOOM-aster"), True, id="perm_err"),
        pytest.param("builder_error", m.ServiceUnavailableError("down"), False, id="b_transport"),
        pytest.param("builder_error", AsterError(429, "rate limited"), False, id="b_429"),
    ],
)
async def test_transient_failures_keep_bound_snapshot_as_stale(
    builder_env, attr: str, err: Exception, check_reason: bool
) -> None:
    db, rt, svc = builder_env
    await _seed_builder(db)
    setattr(rt, attr, err)
    dto = await svc.account_builder(7, refresh=True)
    _chk(dto, S.STALE, rem=M.REFRESH, builder_address_masked="0x2576…6EF8")
    if check_reason:
        assert dto.reason is R.TRANSIENT_UNAVAILABLE and dto.max_fee_rate == "0.0001"
        assert dto.verified_at == NOW


async def test_transient_failure_without_snapshot_is_unavailable(builder_env) -> None:
    db, rt, svc = builder_env
    await _seed_builder(db)
    await AccountRepo(db).clear_builder_snapshot("tg-7")
    rt.permission_error = RuntimeError("aster-is-down")
    _chk(await svc.account_builder(7, refresh=True), S.UNAVAILABLE, rem=M.REFRESH)


@pytest.mark.parametrize(
    ("setup", "reason", "check_cleared"),
    [
        pytest.param(
            ("rec", [_bdto(builderAddress=OTHER_BUILDER)]), R.BUILDER_MISMATCH, True, id="mismatch"
        ),
        pytest.param(("rec", [_bdto(maxFeeRate="0.0002")]), R.FEE_MISMATCH, False, id="fee"),
        pytest.param(("rec", []), R.BUILDER_NOT_CONFIRMED, False, id="empty"),
        pytest.param(
            ("err", AsterError(-2015, "Invalid API-key")), R.AGENT_INVALID, True, id="revoked"
        ),
    ],
)
async def test_blocked_refresh_reasons_and_proof_invalidation(
    builder_env, setup: tuple[str, Any], reason: Any, check_cleared: bool
) -> None:
    db, rt, svc = builder_env
    await _seed_builder(db)
    if setup[0] == "rec":
        rt.builder_records = setup[1]
    else:
        rt.permission_error = setup[1]
    _chk(await svc.account_builder(7, refresh=True), S.BLOCKED, reason, M.REAUTHORIZE)
    if check_cleared:
        snap = await AccountRepo(db).get_builder_snapshot("tg-7")
        assert (
            snap is not None
            and snap["builder_address"] is None
            and snap["builder_verified_at"] is None
        )


async def test_identity_race_never_stores_old_proof(builder_env) -> None:
    db, rt, svc = builder_env
    await _seed_builder(db)
    rt.rotate_on_read = True
    _chk(await svc.account_builder(7, refresh=True), S.STALE, R.IDENTITY_CHANGED, M.REFRESH)
    snap = await AccountRepo(db).get_builder_snapshot("tg-7")
    assert (
        snap is not None and snap["builder_address"] is None and snap["builder_verified_at"] is None
    )
    assert rt.versions[0] != rt.versions[-1]


async def test_disabled_account_is_blocked_disconnected(builder_env) -> None:
    db, _, svc = builder_env
    await AccountRepo(db).set_identity_direct("tg-7")
    await db.execute_write("UPDATE accounts SET enabled=0 WHERE id='tg-7'")
    _chk(await svc.account_builder(7, refresh=False), S.BLOCKED, R.ACCOUNT_DISCONNECTED)


async def test_trust_verdict_true_only_for_verified(builder_env) -> None:
    db, _, svc = builder_env
    assert await svc._builder_verified("tg-7") is False
    await _seed_builder(db)
    assert await svc._builder_verified("tg-7") is True
    assert (await svc.account_builder(7, refresh=True)).state is S.VERIFIED
    assert await svc._builder_verified("tg-7") is True


async def test_cached_read_never_serves_stale_as_verified(builder_env) -> None:
    db, rt, svc = builder_env
    await _seed_builder(db)
    await AgentValidationRepo(db).upsert("tg-7", validation=_val(signer=NEW_SIGNER))
    rt.signer = SIGNER_ADDR
    assert (await svc.account_builder(7, refresh=False)).state is not S.VERIFIED


@pytest.mark.parametrize(
    ("mode", "exc"),
    [
        pytest.param("direct", m.ValidationError, id="direct_account"),
        pytest.param("verified", m.ValidationError, id="verified_not_required"),
        pytest.param("disabled", m.ValidationError, id="disabled_builder"),
        pytest.param("no_onboarding", m.ServiceUnavailableError, id="without_onboarding"),
    ],
)
async def test_reauthorize_prepare_rejections(builder_env, mode: str, exc: type[Exception]) -> None:
    db, rt, svc_no_onb = builder_env
    svc = svc_no_onb if mode == "no_onboarding" else _svc(rt, onboarding=FakeBuilderOnboarding())
    if mode in {"verified", "disabled"}:
        await _seed_builder(db)
    if mode == "verified":
        assert (await svc.account_builder(7, refresh=False)).state is S.VERIFIED
    if mode == "disabled":
        await db.execute_write("UPDATE accounts SET enabled=0 WHERE id='tg-7'")
    with pytest.raises(exc):
        await svc.builder_reauthorize_prepare(7)


async def test_reauthorize_prepare_allowed_from_expiring(builder_env) -> None:
    db, rt, _ = builder_env
    await _seed_builder(db)
    await _seed_expiring(db, rt)
    onb = FakeBuilderOnboarding()
    res = await _svc(rt, onboarding=onb).builder_reauthorize_prepare(7)
    assert res.pending_id == "reauth-test-1" and onb.prepare_calls == [7]


async def test_reauthorize_submit_returns_paused_result(builder_env) -> None:
    _, rt, _ = builder_env
    onb = FakeBuilderOnboarding()
    res = await _svc(rt, onboarding=onb).builder_reauthorize_submit(7, "reauth-test-1", SIG_HEX)
    assert res.account_id == "tg-7" and res.paused is True and res.max_fee_rate == "0.0001"
    assert len(onb.submit_calls) == 1 and onb.submit_calls[0].telegram_user_id == 7
    assert SIGNER_ADDR not in (res.signer_masked or "")


async def test_unowned_user_gets_authorization_error(builder_env) -> None:
    _, _, svc = builder_env
    with pytest.raises(m.AuthorizationError):
        await svc.account_builder(8, refresh=False)


async def test_unexpected_failure_maps_to_unavailable(
    builder_env, monkeypatch: pytest.MonkeyPatch
) -> None:
    _, _, svc = builder_env

    async def boom(*_a: Any, **_kw: Any) -> None:
        raise RuntimeError("SECRET-boom")

    monkeypatch.setattr(svc, "_owned_account", boom)
    with pytest.raises(m.ServiceUnavailableError):
        await svc.account_builder(7, refresh=True)


async def test_garbage_identity_source_reads_as_direct(builder_env) -> None:
    _, _, svc = builder_env
    ctx = m.UserContext(user_id=7, chat_id=700, account_id="tg-7", allowed=True)
    row = {"user_address": USER_ADDR, "identity_source": "builder-legacy", "enabled": 1}
    dto = await svc._account_builder_for(ctx, row, "tg-7", refresh=False)
    _chk(dto, S.NOT_APPLICABLE, identity_source="direct")


async def test_verified_beyond_ttl_reads_as_stale(builder_env) -> None:
    db, _, svc = builder_env
    await _seed_builder(db, NOW - timedelta(seconds=3600))
    _chk(
        await svc.account_builder(7, refresh=False),
        S.STALE,
        rem=M.REFRESH,
        builder_address_masked="0x2576…6EF8",
    )


@pytest.mark.parametrize("kind", ["version_error", "missing_config"])
async def test_builder_refresh_precondition_unavailable(
    builder_env, monkeypatch: pytest.MonkeyPatch, kind: str
) -> None:
    db, rt, svc = builder_env
    await _seed_builder(db)
    if kind == "version_error":

        async def no_ver(_aid: str) -> str:
            raise m.ServiceUnavailableError("version gone")

        monkeypatch.setattr(rt, "account_version", no_ver)
    else:
        rt.cfg.builder_address = ""
    with pytest.raises(m.ServiceUnavailableError):
        await svc.account_builder(7, refresh=True)


async def test_disconnect_mid_read_blocks_without_proof(
    builder_env, monkeypatch: pytest.MonkeyPatch
) -> None:
    db, rt, svc = builder_env
    await _seed_builder(db)
    calls = {"n": 0}

    async def vanishing(_aid: str) -> str:
        calls["n"] += 1
        if calls["n"] > 1:
            raise m.ServiceUnavailableError("credentials gone")
        return "v1"

    monkeypatch.setattr(rt, "account_version", vanishing)
    _chk(await svc.account_builder(7, refresh=True), S.BLOCKED, R.ACCOUNT_DISCONNECTED, None)


async def test_prepare_maps_onboarding_error_to_application_error(builder_env) -> None:
    db, rt, _ = builder_env
    await _seed_builder(db)
    await _seed_expiring(db, rt)
    onb = FakeBuilderOnboarding(prep_err=OnboardingError(OnboardingErrorCode.APPROVAL_EXPIRED))
    with pytest.raises(m.OnboardingApplicationError):
        await _svc(rt, onboarding=onb).builder_reauthorize_prepare(7)


@pytest.mark.parametrize(
    ("mode", "exc"),
    [
        pytest.param("blank", m.ValidationError, id="blank_fields"),
        pytest.param("no_onb", m.ServiceUnavailableError, id="without_onboarding"),
        pytest.param("onb_err", m.OnboardingApplicationError, id="onboarding_error"),
        pytest.param("wrong_aid", m.ValidationError, id="mismatched_account"),
    ],
)
async def test_reauthorize_submit_error_paths(builder_env, mode: str, exc: type[Exception]) -> None:
    _, rt, svc_no_onb = builder_env
    if mode == "blank":
        svc = _svc(rt, onboarding=FakeBuilderOnboarding())
        for pid, sig in (("  ", SIG_HEX), ("reauth-1", "  ")):
            with pytest.raises(exc):
                await svc.builder_reauthorize_submit(7, pid, sig)
        return
    if mode == "no_onb":
        svc = svc_no_onb
    elif mode == "onb_err":
        err = OnboardingError(OnboardingErrorCode.SIGNATURE_MISMATCH)
        svc = _svc(rt, onboarding=FakeBuilderOnboarding(sub_err=err))
    else:
        svc = _svc(rt, onboarding=FakeBuilderOnboarding(sub_aid="tg-999"))
    with pytest.raises(exc):
        await svc.builder_reauthorize_submit(7, "reauth-1", SIG_HEX)


async def test_trust_verdict_matches_verified_account(builder_env) -> None:
    db, _, svc = builder_env
    await _seed_builder(db)
    assert (await svc.account_builder(7, refresh=True)).state is S.VERIFIED
    assert await svc._builder_verified("tg-7") is True


@pytest.mark.parametrize(
    "case", ["stale_proof", "expired_agent", "changed_builder", "changed_fee", "signer_replaced"]
)
async def test_trust_verdict_false_for_invalid_proofs(builder_env, case: str) -> None:
    db, rt, svc = builder_env
    await _seed_builder(db, NOW - timedelta(seconds=3600) if case == "stale_proof" else NOW)
    if case == "expired_agent":
        await AgentValidationRepo(db).upsert("tg-7", validation=_val(expired_ms=NOW_MS - 1))
    elif case == "changed_builder":
        rt.cfg.builder_address = OTHER_BUILDER
    elif case == "changed_fee":
        rt.cfg.max_fee_rate = "0.0002"
    elif case == "signer_replaced":
        await AgentValidationRepo(db).upsert("tg-7", validation=_val(signer=NEW_SIGNER))
        rt.signer = SIGNER_ADDR
    assert await svc._builder_verified("tg-7") is False
    if case == "stale_proof":
        assert (await svc.account_builder(7, refresh=False)).state is S.STALE
    elif case == "signer_replaced":
        assert (await svc.account_builder(7, refresh=False)).state is S.BLOCKED


async def test_trust_verdict_accepts_decimal_equivalent_fee_cap(builder_env) -> None:
    db, rt, svc = builder_env
    await _seed_builder(db)
    rt.cfg.max_fee_rate = "0.00010"
    assert (await svc.account_builder(7, refresh=True)).state is S.VERIFIED
    assert await svc._builder_verified("tg-7") is True


@pytest.mark.parametrize(
    "case",
    ["cached_read", "stale_ttl", "transient", "refreshed", "unavailable_no_snap", "blocked"],
)
async def test_evidence_timestamps_reflect_real_proof_only(builder_env, case: str) -> None:
    db, rt, _ = builder_env
    later, ago = NOW + timedelta(seconds=30), NOW - timedelta(seconds=3600)
    await _seed_builder(db, ago if case == "stale_ttl" else NOW)
    if case == "cached_read":
        dto = await _svc(rt, moment=later).account_builder(7, refresh=False)
        _chk(dto, S.VERIFIED, verified_at=NOW, last_check_at=NOW, age_seconds=30)
    elif case == "stale_ttl":
        dto = await _svc(rt, moment=NOW).account_builder(7, refresh=False)
        _chk(dto, S.STALE, last_check_at=ago, age_seconds=3600)
    elif case == "transient":
        rt.permission_error = RuntimeError("aster-is-down")
        dto = await _svc(rt, moment=later).account_builder(7, refresh=True)
        _chk(dto, S.STALE, verified_at=NOW, last_check_at=NOW)
    elif case == "refreshed":
        dto = await _svc(rt, moment=later).account_builder(7, refresh=True)
        _chk(dto, S.VERIFIED, verified_at=later, last_check_at=later, age_seconds=0)
    elif case == "unavailable_no_snap":
        await AccountRepo(db).clear_builder_snapshot("tg-7")
        rt.permission_error = RuntimeError("aster-is-down")
        svc = _svc(rt, moment=later)
        _chk(
            await svc.account_builder(7, refresh=True),
            S.UNAVAILABLE,
            last_check_at=None,
            age_seconds=0,
        )
        _chk(await svc.account_builder(7, refresh=False), S.UNAVAILABLE, last_check_at=None)
    else:
        rt.builder_records = [_bdto(builderAddress=OTHER_BUILDER)]
        _chk(await _svc(rt).account_builder(7, refresh=True), S.BLOCKED, last_check_at=None)


@pytest.mark.parametrize("case", ["builder_mismatch", "revoked_agent"])
async def test_blocked_states_allow_reauthorize_prepare(builder_env, case: str) -> None:
    db, rt, _ = builder_env
    await _seed_builder(db)
    if case == "builder_mismatch":
        rt.builder_records, reason = [_bdto(builderAddress=OTHER_BUILDER)], R.BUILDER_MISMATCH
    else:
        rt.permission_error, reason = AsterError(-2015, "Invalid API-key"), R.AGENT_INVALID
    onb = FakeBuilderOnboarding()
    svc = _svc(rt, onboarding=onb)
    dto = await svc.account_builder(7, refresh=True)
    _chk(dto, S.BLOCKED, reason)
    if case == "builder_mismatch":
        assert dto.remediation is M.REAUTHORIZE
    snap = await AccountRepo(db).get_builder_snapshot("tg-7")
    assert snap is not None and snap["builder_address"] is None
    assert (await svc.builder_reauthorize_prepare(7)).pending_id == "reauth-test-1"
    assert onb.prepare_calls == [7] and (case != "builder_mismatch" or rt.pause_calls == ["tg-7"])


@pytest.mark.parametrize("clear_snap", [False, True], ids=["transient_stale", "no_snap"])
async def test_transient_or_unavailable_does_not_open_reauthorize(
    builder_env, clear_snap: bool
) -> None:
    db, rt, _ = builder_env
    await _seed_builder(db)
    if clear_snap:
        await AccountRepo(db).clear_builder_snapshot("tg-7")
    rt.permission_error = RuntimeError("aster-is-down")
    onb = FakeBuilderOnboarding()
    svc = _svc(rt, onboarding=onb)
    assert (await svc.account_builder(7, refresh=True)).state is (
        S.UNAVAILABLE if clear_snap else S.STALE
    )
    with pytest.raises(m.ValidationError):
        await svc.builder_reauthorize_prepare(7)
    assert onb.prepare_calls == []


async def test_reauthorize_prepare_pauses_before_payload(builder_env) -> None:
    db, rt, _ = builder_env
    await _seed_builder(db)
    await _seed_open_policy(db)
    await _seed_expiring(db, rt)
    onb = FakeBuilderOnboarding(require_paused=rt)
    svc = _svc(rt, onboarding=onb)
    assert (await svc.builder_reauthorize_prepare(7)).pending_id == "reauth-test-1"
    assert rt.pause_calls == ["tg-7"] and onb.prepare_calls == [7]
    pol = await svc._settings.get_policy("tg-7")
    assert pol is not None and pol.allow_new_entries is False


async def test_reauthorize_prepare_fails_closed_when_pause_fails(builder_env) -> None:
    db, rt, _ = builder_env
    await _seed_builder(db)
    await _seed_open_policy(db)
    await _seed_expiring(db, rt)
    rt.pause_error = RuntimeError("drain failed")
    onb = FakeBuilderOnboarding()
    svc = _svc(rt, onboarding=onb)
    with pytest.raises(m.ServiceUnavailableError):
        await svc.builder_reauthorize_prepare(7)
    assert onb.prepare_calls == []
    pol = await svc._settings.get_policy("tg-7")
    assert pol is not None and pol.allow_new_entries is False


async def test_reauthorize_submit_keeps_account_paused(builder_env) -> None:
    db, rt, _ = builder_env
    await _seed_builder(db)
    await _seed_open_policy(db)
    await _seed_expiring(db, rt)
    svc = _svc(rt, onboarding=FakeBuilderOnboarding())
    await svc.builder_reauthorize_prepare(7)
    assert (await svc.builder_reauthorize_submit(7, "reauth-test-1", SIG_HEX)).paused is True
    pol = await svc._settings.get_policy("tg-7")
    assert pol is not None and pol.allow_new_entries is False


async def test_pre_lock_direct_replacement_cannot_be_repromoted(
    builder_env, monkeypatch: pytest.MonkeyPatch
) -> None:
    db, rt, svc = builder_env
    await _seed_builder(db)
    real_row, calls = svc._account_row, {"n": 0}

    async def row_with_race(aid: str) -> Any:
        calls["n"] += 1
        if calls["n"] == 2:
            rt.signer, rt.version = NEW_SIGNER, "v2"
            await AccountRepo(db).set_identity_direct("tg-7")
            await AgentValidationRepo(db).upsert("tg-7", validation=_val(signer=NEW_SIGNER))
        return await real_row(aid)

    monkeypatch.setattr(svc, "_account_row", row_with_race)
    dto = await svc.account_builder(7, refresh=True)
    assert calls["n"] >= 2
    _chk(dto, S.NOT_APPLICABLE, identity_source="direct")
    snap = await AccountRepo(db).get_builder_snapshot("tg-7")
    assert snap is not None and snap["identity_source"] == "direct"
    assert snap["builder_address"] is None and snap["builder_verified_at"] is None


async def test_trust_verdict_false_for_expiring_agent(builder_env) -> None:
    db, rt, svc = builder_env
    await _seed_builder(db)
    await _seed_expiring(db, rt, days=5)
    assert await svc._builder_proof_fresh("tg-7") is True
    assert await svc._builder_verified("tg-7") is False


async def test_expiring_cached_proof_reads_expiring_with_rails_false(builder_env) -> None:
    db, rt, svc = builder_env
    await _seed_builder(db)
    await _seed_expiring(db, rt, days=5)
    _chk(await svc.account_builder(7, refresh=False), S.EXPIRING, R.AGENT_EXPIRING, M.REAUTHORIZE)
    assert await svc._builder_verified("tg-7") is False
    assert (await svc.dashboard(7, refresh=False)).builder_verified is False
    assert (await svc.status(7, refresh=False)).builder_verified is False


@pytest.mark.parametrize("has_ev", [False, True], ids=["no_invented_time", "uses_permission_time"])
async def test_direct_account_check_time_evidence(builder_env, has_ev: bool) -> None:
    db, _, svc = builder_env
    checked = NOW - timedelta(hours=1)
    if has_ev:
        await AgentValidationRepo(db).upsert(
            "tg-7", validation=_val(checked_at=checked.isoformat())
        )
    dto = await svc.account_builder(7, refresh=False)
    assert dto.identity_source == "direct"
    if has_ev:
        assert dto.last_check_at == checked and dto.age_seconds == 3600
    else:
        _chk(dto, S.NOT_APPLICABLE, last_check_at=None)
