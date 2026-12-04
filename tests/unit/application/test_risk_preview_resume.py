"""S1.4 remainder: risk preview budgets and resume confirmation context."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from decimal import Decimal as D
from typing import Any

import pytest

from copytradeaster.application.adapters_onboarding import read_account_version
from copytradeaster.application.models import (
    AuthorizationError,
    Confirmation,
    ConfirmationAction,
    SnapshotFreshness,
    StaleOperationError,
    SystemState,
)
from copytradeaster.application.service import UserApplicationService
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
from tests.support import make_agent_validation

NOW = datetime(2026, 9, 6, 12, 0, tzinfo=UTC)
USER_ID, USER_ADDRESS = 7, "0x" + "11" * 20
FAR_FUTURE_MS = int((NOW + timedelta(days=30)).timestamp() * 1000)


class PreviewRuntime:
    def __init__(self, db: Database) -> None:
        self.db = db
        self.snapshot: dict[str, Any] | None = {"positions": {}, "available_usdt": "1240"}
        self.snapshot_at: datetime | None = NOW
        self.master_open, self.master_error = True, None

    async def cached_snapshot(self, _aid: str):
        return None if self.snapshot is None else (self.snapshot, self.snapshot_at)

    async def account_version(self, _aid: str) -> str:
        return "v1"

    async def master_has_open_positions(self) -> bool:
        if self.master_error is not None:
            raise self.master_error
        return self.master_open


def _validation(**ov: Any) -> AgentValidation:
    defaults: dict[str, Any] = {
        "signer": USER_ADDRESS,
        "expired_ms": FAR_FUTURE_MS,
        "ip_whitelist": "127.0.0.1/32",
        "checked_at": NOW.isoformat(),
    }
    val = make_agent_validation(**(defaults | ov))
    assert isinstance(val, AgentValidation)
    return val


@pytest.fixture
async def preview_env(db: Database):
    await AccountRepo(db).upsert("h1", "follower", "h1", USER_ADDRESS)
    await TelegramUserRepo(db).upsert(USER_ID, 700, account_id="h1")
    await SettingsRepo(db).upsert_policy(
        RiskPolicy(D("0.01"), 3, D("0.02"), enabled=True, allow_new_entries=True), "h1"
    )
    rt: Any = PreviewRuntime(db)
    return (
        db,
        rt,
        UserApplicationService(rt, admin_ids=[100], clock=lambda: NOW, testnet_check=True),
    )


async def test_preview_computes_every_allowed_step(preview_env) -> None:
    _, _, svc = preview_env
    preview = await svc.risk_preview(USER_ID)
    assert (preview.available_usdt, preview.freshness, preview.snapshot_captured_at) == (
        D("1240"),
        SnapshotFreshness.FRESH,
        NOW,
    )
    assert len(preview.steps) == 10
    assert (preview.steps[0].risk_percent, preview.steps[-1].risk_percent) == (
        D("0.005"),
        D("0.05"),
    )
    assert next(s for s in preview.steps if s.risk_percent == D("0.02")).budget_usdt == D("24.80")
    assert all(isinstance(s.budget_usdt, D) for s in preview.steps)


async def test_preview_without_balance_yields_empty_steps(preview_env) -> None:
    _, rt, svc = preview_env
    rt.snapshot = None
    preview = await svc.risk_preview(USER_ID)
    assert (preview.available_usdt, preview.steps, preview.freshness) == (
        None,
        (),
        SnapshotFreshness.UNAVAILABLE,
    )


async def test_preview_labels_stale_snapshot_but_still_computes(preview_env) -> None:
    _, rt, svc = preview_env
    rt.snapshot_at = NOW - timedelta(hours=1)
    preview = await svc.risk_preview(USER_ID)
    assert preview.freshness is SnapshotFreshness.STALE and len(preview.steps) == 10


async def test_preview_rejects_foreign_user(preview_env) -> None:
    _, _, svc = preview_env
    with pytest.raises(AuthorizationError):
        await svc.risk_preview(999)


async def test_resume_confirmation_carries_proven_context(preview_env) -> None:
    db, _, svc = preview_env
    await AgentValidationRepo(db).upsert("h1", validation=_validation())
    conf = await svc.begin_confirmation(USER_ID, ConfirmationAction.RESUME)
    assert isinstance(conf, Confirmation) and conf.resume_context is not None
    ctx = conf.resume_context
    assert (ctx.master_in_position, ctx.snapshot_freshness, ctx.permission_ok) == (
        True,
        SnapshotFreshness.FRESH,
        True,
    )


async def test_resume_context_degrades_to_unknown_without_failing(preview_env) -> None:
    _, rt, svc = preview_env
    rt.master_error = RuntimeError("master read failed")
    conf = await svc.begin_confirmation(USER_ID, ConfirmationAction.RESUME)
    assert conf.resume_context is not None
    assert (conf.resume_context.master_in_position, conf.resume_context.permission_ok) == (
        None,
        None,
    )


@pytest.mark.parametrize(
    "ov",
    [
        pytest.param({"can_withdraw": True}, id="can_withdraw"),
        pytest.param({"ip_whitelist": ""}, id="empty_whitelist"),
    ],
)
async def test_resume_context_reports_invalid_permission_as_not_ok(
    preview_env, ov: dict[str, Any]
) -> None:
    db, _, svc = preview_env
    await AgentValidationRepo(db).upsert("h1", validation=_validation(**ov))
    conf = await svc.begin_confirmation(USER_ID, ConfirmationAction.RESUME)
    assert conf.resume_context is not None and conf.resume_context.permission_ok is False


async def test_preview_serves_disabled_account(preview_env) -> None:
    db, _, svc = preview_env
    await db.execute_write("UPDATE accounts SET enabled=0 WHERE id='h1'")
    preview = await svc.risk_preview(USER_ID)
    assert preview.available_usdt == D("1240") and len(preview.steps) == 10


async def test_non_resume_confirmation_carries_no_context(preview_env) -> None:
    _, _, svc = preview_env
    assert (
        await svc.begin_confirmation(USER_ID, ConfirmationAction.DISCONNECT)
    ).resume_context is None


async def test_first_resume_succeeds_when_initial_agent_validation_missing_and_blocks_rotation(
    db: Database,
) -> None:
    creds = SqliteCredentials(db, bytes.fromhex("11" * 32))
    await creds.load()
    await creds.import_identity("copyc2", USER_ADDRESS, "0x" + "22" * 32, "follower", "copyc2")
    signer = creds.identity("copyc2").signer
    await TelegramUserRepo(db).upsert(USER_ID, 700, account_id="copyc2")
    await SettingsRepo(db).set_flag("ready", "true")
    await SettingsRepo(db).upsert_policy(
        RiskPolicy(D("0.01"), 5, D("0.05"), enabled=True, allow_new_entries=False), "copyc2"
    )
    rotate, resumed = False, []

    class _ResumeRuntime:
        def __init__(self, database: Database) -> None:
            self.db = database

        async def system_state(self) -> SystemState:
            return SystemState.READY

        async def is_account_registered(self, _aid: str) -> bool:
            return True

        async def account_version(self, aid: str) -> str | None:
            return await read_account_version(self.db, aid)

        async def cached_snapshot(self, _aid: str):
            return {"positions": {}, "available_usdt": "1000"}, NOW

        async def refresh_snapshot(self, _aid: str):
            return {"positions": {}, "available_usdt": "1000"}, NOW

        async def master_has_open_positions(self) -> bool:
            return False

        async def refresh_agent_permission(self, aid: str) -> AgentValidation:
            if rotate:
                await self.db.execute_write(
                    "UPDATE credentials SET updated_at=? WHERE account_id=?",
                    ("2099-01-01T00:00:00+00:00", aid),
                )
            return _validation(signer=signer)

        async def validate_resume_safety(self, _aid: str, _snap: Any) -> None:
            return None

        async def permission_override_allowed(self, _aid: str) -> bool:
            return False

        async def resume_account(self, aid: str) -> None:
            resumed.append(aid)

        async def reconcile_account(self, _aid: str) -> None:
            return None

    rt: Any = _ResumeRuntime(db)
    svc = UserApplicationService(rt, admin_ids=[100], clock=lambda: NOW, testnet_check=True)

    ver = await read_account_version(db, "copyc2")
    assert ver is not None and ":-:1" in ver
    conf = await svc.begin_confirmation(USER_ID, ConfirmationAction.RESUME)
    assert (await svc.resume(USER_ID, confirmation=conf)).account_id == "copyc2"
    pol = await SettingsRepo(db).get_policy("copyc2")
    assert pol is not None and pol.allow_new_entries is True and resumed == ["copyc2"]

    await SettingsRepo(db).patch_policy("copyc2", allow_new_entries=False)
    await db.execute_write("DELETE FROM agent_validations WHERE account_id='copyc2'")
    rotate = True
    conf2 = await svc.begin_confirmation(USER_ID, ConfirmationAction.RESUME)
    with pytest.raises(StaleOperationError, match="account credentials changed during resume"):
        await svc.resume(USER_ID, confirmation=conf2)
