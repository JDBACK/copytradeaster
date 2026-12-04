"""P2.6 reauthorization store regression tests (SqliteOnboardingStore)."""

from __future__ import annotations

from datetime import UTC, datetime
from decimal import Decimal
from types import SimpleNamespace
from typing import Any

import pytest

from copytradeaster.application.adapters import AppStage2RuntimeAdapter, SqliteOnboardingStore
from copytradeaster.application.models import ServiceUnavailableError
from copytradeaster.aster.trading_api import AsterError
from copytradeaster.credentials.service import SqliteCredentials
from copytradeaster.domain.models import RiskPolicy
from copytradeaster.storage.database import Database
from copytradeaster.storage.repositories import (
    AccountRepo,
    AgentValidation,
    AgentValidationRepo,
    SettingsRepo,
    TelegramUserRepo,
)
from tests.support import make_agent_validation, make_builder_dto
from tests.unit.aster.conftest import KEY, SIGNER, USER

NOW = datetime(2026, 9, 3, 12, 0, tzinfo=UTC)
BUILDER = "0x2576e9E40A9280721CC15c57BA2F2E1C1c536EF8"
OTHER_SIGNER = "0x" + "44" * 20
POLICY = RiskPolicy(Decimal("0.01"), 3, Decimal("0.02"), enabled=True, allow_new_entries=True)


def _val(signer: str = SIGNER) -> AgentValidation:
    v = make_agent_validation(
        signer=signer,
        expired_ms=2_000_000_000_000,
        ip_whitelist="127.0.0.1/32",
        checked_at=NOW.isoformat(),
    )
    assert isinstance(v, AgentValidation)
    return v


@pytest.fixture
async def reauth_env(db: Database):
    users = TelegramUserRepo(db)
    await AccountRepo(db).upsert("tg-7", "follower", "tg-7", USER)
    await users.upsert(7, 700, account_id="tg-7")
    creds = SqliteCredentials(db, bytes.fromhex("11" * 32))
    await creds.import_identity("tg-7", USER, KEY, "follower", "tg-7")
    await AgentValidationRepo(db).upsert("tg-7", validation=_val())
    await SettingsRepo(db).upsert_policy(POLICY, "tg-7")
    return SimpleNamespace(db=db, store=SqliteOnboardingStore(db, creds, users))


async def _make_builder(env: Any) -> None:
    await AccountRepo(env.db).set_builder_snapshot(
        "tg-7",
        builder_address=BUILDER,
        builder_name="copytradeaster",
        builder_max_fee_rate="0.0001",
        builder_agent_expires_at_ms=2_000_000_000_000,
        builder_verified_at="2026-01-01T00:00:00+00:00",
    )


def _commit_kw(expected: str, **ov: Any) -> dict[str, Any]:
    return {
        "account_id": "tg-7",
        "telegram_user_id": 7,
        "validation": _val(),
        "builder_address": BUILDER,
        "builder_name": "copytradeaster",
        "builder_max_fee_rate": "0.0001",
        "builder_agent_expires_at_ms": 2_000_000_000_000,
        "builder_verified_at": NOW.isoformat(),
        "expected_version": expected,
        **ov,
    }


async def test_context_none_for_direct_account(reauth_env) -> None:
    assert await reauth_env.store.get_reauthorize_context(7) is None


async def test_context_returns_current_identity_for_builder(reauth_env) -> None:
    await _make_builder(reauth_env)
    ctx = await reauth_env.store.get_reauthorize_context(7)
    assert ctx is not None and (ctx.account_id, ctx.user_address, ctx.signer_address) == (
        "tg-7",
        USER,
        SIGNER,
    )


async def test_context_none_when_disabled_or_unvalidated(reauth_env) -> None:
    await _make_builder(reauth_env)
    await reauth_env.db.execute_write("UPDATE accounts SET enabled=0 WHERE id='tg-7'")
    assert await reauth_env.store.get_reauthorize_context(7) is None
    await reauth_env.db.execute_write("UPDATE accounts SET enabled=1 WHERE id='tg-7'")
    await reauth_env.db.execute_write("DELETE FROM agent_validations WHERE account_id='tg-7'")
    assert await reauth_env.store.get_reauthorize_context(7) is None


async def test_account_version_tracks_identity(reauth_env) -> None:
    ver = await reauth_env.store.account_version("tg-7")
    assert ver is not None and SIGNER in ver and ver.endswith(":1")
    assert await reauth_env.store.account_version("tg-missing") is None


async def test_commit_reauthorization_repairs_proof_paused(reauth_env) -> None:
    await _make_builder(reauth_env)
    expected = await reauth_env.store.account_version("tg-7")
    assert expected is not None
    await reauth_env.store.commit_reauthorization(**_commit_kw(expected))

    snap = await AccountRepo(reauth_env.db).get_builder_snapshot("tg-7")
    assert snap is not None and (
        snap["identity_source"],
        snap["builder_address"],
        snap["builder_verified_at"],
    ) == ("builder", BUILDER, NOW.isoformat())
    row = await reauth_env.db.fetchone(
        "SELECT allow_new_entries FROM copy_settings WHERE account_id='tg-7'"
    )
    assert row is not None and int(row["allow_new_entries"]) == 0


@pytest.mark.parametrize(
    ("ov", "match", "check_preserved"),
    [
        pytest.param(
            {"expected_version": "stale-version"}, "identity changed", True, id="stale_version"
        ),
        pytest.param(
            {"validation": _val(signer=OTHER_SIGNER)}, "signer", False, id="signer_mismatch"
        ),
        pytest.param({"telegram_user_id": 8}, "own", False, id="foreign_user"),
    ],
)
async def test_commit_reauthorization_rejects_mismatches(
    reauth_env, ov: dict[str, Any], match: str, check_preserved: bool
) -> None:
    await _make_builder(reauth_env)
    expected = await reauth_env.store.account_version("tg-7")
    assert expected is not None
    with pytest.raises(ValueError, match=match):
        await reauth_env.store.commit_reauthorization(**_commit_kw(expected, **ov))
    if check_preserved:
        snap = await AccountRepo(reauth_env.db).get_builder_snapshot("tg-7")
        assert snap is not None and snap["builder_verified_at"] == "2026-01-01T00:00:00+00:00"


async def test_context_none_for_unknown_user_or_missing_account(reauth_env) -> None:
    assert await reauth_env.store.get_reauthorize_context(999) is None
    await TelegramUserRepo(reauth_env.db).upsert(9, 900)
    assert await reauth_env.store.get_reauthorize_context(9) is None


async def test_commit_reauthorization_rejects_inactive_or_vanished_identity(reauth_env) -> None:
    await _make_builder(reauth_env)
    expected = await reauth_env.store.account_version("tg-7")
    assert expected is not None
    kw = _commit_kw(expected)

    await reauth_env.db.execute_write("UPDATE accounts SET enabled=0 WHERE id='tg-7'")
    with pytest.raises(ValueError, match="not active"):
        await reauth_env.store.commit_reauthorization(**kw)

    await reauth_env.db.execute_write("UPDATE accounts SET enabled=1 WHERE id='tg-7'")
    await reauth_env.db.execute_write("DELETE FROM credentials WHERE account_id='tg-7'")
    with pytest.raises(ValueError, match="identity is gone"):
        await reauth_env.store.commit_reauthorization(**kw)


def _builder_adapter(result: Any) -> AppStage2RuntimeAdapter:
    class _Client:
        async def builder(self, _aid: str) -> Any:
            if isinstance(result, Exception):
                raise result
            return result

    class _Reg:
        def get(self, aid: str) -> Any:
            return SimpleNamespace(client=_Client()) if aid == "tg-7" else None

    app: Any = SimpleNamespace(
        db=None, cfg=SimpleNamespace(is_testnet=True), credentials=None, follower_registry=_Reg()
    )
    return AppStage2RuntimeAdapter(app)


async def test_refresh_builder_record_returns_typed_list() -> None:
    rec = make_builder_dto(userAddress=USER, builderAddress=BUILDER)
    records = await _builder_adapter([rec]).refresh_builder_record("tg-7")
    assert len(records) == 1 and records[0].builder_address == BUILDER


@pytest.mark.parametrize(
    ("result", "aid", "exc"),
    [
        pytest.param([], "tg-missing", KeyError, id="missing_runtime"),
        pytest.param(AsterError(-1007, "timeout"), "tg-7", ServiceUnavailableError, id="transient"),
        pytest.param(AsterError(-2015, "bad key"), "tg-7", AsterError, id="rejection"),
        pytest.param({"not": "a-list"}, "tg-7", ServiceUnavailableError, id="non_list"),
    ],
)
async def test_refresh_builder_record_errors(result: Any, aid: str, exc: type[Exception]) -> None:
    with pytest.raises(exc):
        await _builder_adapter(result).refresh_builder_record(aid)


async def test_find_identity_conflict_pins_legacy_reonboard_policy(reauth_env) -> None:
    legacy_user = "0x" + "ab" * 20
    await AccountRepo(reauth_env.db).upsert("legacy-1", "follower", "legacy-1", legacy_user)
    await reauth_env.db.execute_write("UPDATE accounts SET enabled=0 WHERE id='legacy-1'")
    users = TelegramUserRepo(reauth_env.db)
    await users.upsert(11, 1100, account_id="legacy-1")
    await users.upsert(12, 1200)
    assert await reauth_env.store.find_identity_conflict(11, legacy_user) == "owner"
    assert await reauth_env.store.find_identity_conflict(12, legacy_user) == "address"
