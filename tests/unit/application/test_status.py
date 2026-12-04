"""P2.5 System Status application regression tests."""

from __future__ import annotations

import json
from dataclasses import asdict
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from typing import Any

import pytest

from copytradeaster.application import models as m
from copytradeaster.application.service import UserApplicationService
from copytradeaster.aster.trading_api import AsterError, RateLimitError
from copytradeaster.domain.models import RiskPolicy
from copytradeaster.storage.database import Database
from copytradeaster.storage.repositories import (
    AccountRepo,
    AgentValidation,
    AgentValidationRepo,
    SettingsRepo,
    TelegramUserRepo,
)
from tests.support import FakeCredentials, make_agent_validation

NOW = datetime(2026, 8, 23, 12, 0, tzinfo=UTC)
USER_ADDR, SIGNER_ADDR = "0x" + "11" * 20, "0x" + "22" * 20
S, A, P, R, M = (
    m.StatusState,
    m.AsterState,
    m.PermissionsState,
    m.StatusReason,
    m.StatusRemediation,
)


def _val(**ov: Any) -> AgentValidation:
    base: dict[str, Any] = {
        "signer": SIGNER_ADDR,
        "expired_ms": 2_000_000_000_000,
        "ip_whitelist": "127.0.0.1/32",
        "checked_at": NOW.isoformat(),
    }
    res = make_agent_validation(**(base | ov))
    assert isinstance(res, AgentValidation)
    return res


def _chk(
    dto: m.StatusDTO, st: m.StatusState, reason: m.StatusReason, rem: Any = ..., **kw: Any
) -> None:
    assert dto.state is st and dto.reason is reason
    if rem is not ...:
        assert dto.remediation is rem
    for k, v in kw.items():
        assert getattr(dto, k) == v


class FakeStatusRuntime:
    def __init__(self, db: Database) -> None:
        self.db, self.testnet, self.ready = db, True, True
        self.settings = SettingsRepo(db)
        self.credentials = FakeCredentials(default_signer=SIGNER_ADDR)
        self.registered = {"tg-7"}
        empty: tuple[dict[str, Any], datetime] = ({"positions": {}, "open_orders": []}, NOW)
        self.cached: tuple[dict[str, Any], datetime] | None = empty
        self.refreshed: tuple[dict[str, Any], datetime] | None = empty
        self.refresh_error: Exception | None = None
        self.permission_record: AgentValidation | None = _val()
        self.permission_error: Exception | None = None
        self.override_allowed, self.permission_refresh_calls = False, 0
        self.snapshot_calls: list[str] = []

    async def cached_snapshot(self, aid: str) -> Any:
        self.snapshot_calls.append(f"cached:{aid}")
        return self.cached

    async def refresh_snapshot(self, aid: str) -> Any:
        self.snapshot_calls.append(f"refresh:{aid}")
        if self.refresh_error is not None:
            raise self.refresh_error
        return self.refreshed

    async def is_account_registered(self, aid: str) -> bool:
        return aid in self.registered

    async def refresh_agent_permission(self, _aid: str) -> AgentValidation:
        self.permission_refresh_calls += 1
        if self.permission_error is not None:
            raise self.permission_error
        assert self.permission_record is not None
        return self.permission_record

    async def permission_override_allowed(self, _aid: str) -> bool:
        return self.override_allowed


@pytest.fixture
async def status_env(db: Database):
    await AccountRepo(db).upsert("tg-7", "follower", "tg-7", USER_ADDR)
    await TelegramUserRepo(db).upsert(7, 700, account_id="tg-7")
    await TelegramUserRepo(db).upsert(8, 800)
    settings = SettingsRepo(db)
    pol = RiskPolicy(Decimal("0.01"), 3, Decimal("0.02"), enabled=True, allow_new_entries=False)
    await settings.upsert_policy(pol, "tg-7")
    await settings.set_flags({"ready": "true", "allow_new_entries": "true"})
    rt: Any = FakeStatusRuntime(db)
    return db, rt, UserApplicationService(rt, admin_ids=[100], clock=lambda: NOW)


async def _seed_val(db: Database, checked_at: datetime) -> None:
    await AgentValidationRepo(db).upsert("tg-7", validation=_val(checked_at=checked_at.isoformat()))


def _pos(n: int) -> dict[str, Any]:
    return {"positions": {f"key-{i}": {"qty": "1"} for i in range(n)}, "open_orders": []}


async def test_fresh_status_is_ready(status_env) -> None:
    _, rt, svc = status_env
    dto = await svc.status(7, refresh=True)
    _chk(
        dto,
        S.READY,
        R.NONE,
        None,
        copy_state=m.CopyState.PAUSED,
        aster_state=A.OK,
        permissions_state=P.VALID,
    )
    assert dto.system_state.value == "ready" and dto.positions_count == 0
    assert (
        dto.account_masked
        and USER_ADDR not in dto.account_masked
        and dto.signer_masked == "0x2222…2222"
    )
    assert dto.snapshot_captured_at == NOW and dto.last_check_at == NOW and dto.age_seconds == 0
    assert rt.permission_refresh_calls == 1


async def test_refresh_false_is_cheap_cached_read(status_env) -> None:
    db, rt, svc = status_env
    await _seed_val(db, NOW - timedelta(seconds=10))
    dto = await svc.status(7, refresh=False)
    _chk(dto, S.READY, R.NONE, aster_state=A.OK, permissions_state=P.VALID)
    assert rt.permission_refresh_calls == 0
    assert any(c.startswith("cached:") for c in rt.snapshot_calls)
    assert not any(c.startswith("refresh:") for c in rt.snapshot_calls)


async def test_active_copy_matches_dashboard_and_stays_ready(status_env) -> None:
    db, _, svc = status_env
    await SettingsRepo(db).patch_policy("tg-7", allow_new_entries=True)
    dto, dash = await svc.status(7, refresh=True), await svc.dashboard(7, refresh=True)
    assert dto.copy_state is m.CopyState.ACTIVE and dto.copy_state is dash.copy_state
    assert dto.state is S.READY


async def test_aster_failure_keeps_cached_snapshot_as_stale(status_env) -> None:
    _, rt, svc = status_env
    cap = NOW - timedelta(seconds=10)
    rt.cached, rt.refresh_error = (_pos(2), cap), RuntimeError("SECRET-BOOM-aster-is-down")
    dto = await svc.status(7, refresh=True)
    _chk(dto, S.STALE, R.ASTER_UNAVAILABLE, M.REFRESH, aster_state=A.STALE, positions_count=2)
    assert dto.snapshot_captured_at == cap and dto.last_check_at == cap and dto.age_seconds == 10
    assert "SECRET-BOOM" not in json.dumps(asdict(dto), default=str)


async def test_expired_snapshot_ttl_is_stale(status_env) -> None:
    db, rt, svc = status_env
    await _seed_val(db, NOW)
    rt.cached = (_pos(1), NOW - timedelta(seconds=120))
    dto = await svc.status(7, refresh=False)
    _chk(dto, S.STALE, R.SNAPSHOT_STALE, M.REFRESH, aster_state=A.STALE, positions_count=1)


async def test_missing_snapshot_is_never_ready(status_env) -> None:
    _, rt, svc = status_env
    rt.cached = rt.refreshed = None
    dto = await svc.status(7, refresh=True)
    _chk(dto, S.STALE, R.SNAPSHOT_MISSING, aster_state=A.UNKNOWN, positions_count=None)
    assert dto.snapshot_captured_at is None


@pytest.mark.parametrize(
    ("exc", "forbidden"),
    [
        pytest.param(m.ServiceUnavailableError("signed read is down"), None, id="unavailable"),
        pytest.param(RateLimitError(-1003, "rate limited", 429), None, id="rate_limit_429"),
        pytest.param(AsterError(-1000, "boom", 503), "boom", id="http_503"),
    ],
)
async def test_transient_permission_failure_keeps_cached_snapshot_as_stale(
    status_env, exc: Exception, forbidden: str | None
) -> None:
    db, rt, svc = status_env
    await _seed_val(db, NOW - timedelta(seconds=10))
    rt.permission_error = exc
    dto = await svc.status(7, refresh=True)
    _chk(dto, S.STALE, R.PERMISSION_STALE, M.REFRESH, permissions_state=P.STALE)
    assert dto.permissions.can_read is True and dto.permissions.can_withdraw is False
    if forbidden is not None:
        assert forbidden not in json.dumps(asdict(dto), default=str)


async def test_agent_not_found_permission_failure_is_blocked(status_env) -> None:
    db, rt, svc = status_env
    await _seed_val(db, NOW - timedelta(seconds=10))
    for code in (-2015, -2016):
        rt.permission_error = AsterError(code, "agent not found")
        dto = await svc.status(7, refresh=True)
        _chk(dto, S.BLOCKED, R.PERMISSION_INVALID, M.OPEN_BOT, permissions_state=P.BLOCKED)


async def test_permission_persistence_failure_is_stale_not_blocked(status_env, monkeypatch) -> None:
    db, _, svc = status_env
    await _seed_val(db, NOW - timedelta(seconds=10))

    async def fail_upsert(*_a: Any, **_kw: Any) -> None:
        raise RuntimeError("SECRET-BOOM-upsert-is-down")

    monkeypatch.setattr(svc._validations, "upsert", fail_upsert)
    dto = await svc.status(7, refresh=True)
    _chk(dto, S.STALE, R.PERMISSION_STALE, M.REFRESH, permissions_state=P.STALE)
    assert "SECRET-BOOM" not in json.dumps(asdict(dto), default=str)


async def test_rejected_permission_refresh_is_blocked(status_env) -> None:
    _, rt, svc = status_env
    rt.permission_record = _val(can_read=False)
    dto = await svc.status(7, refresh=True)
    _chk(dto, S.BLOCKED, R.PERMISSION_INVALID, M.OPEN_BOT, permissions_state=P.BLOCKED)


async def test_degraded_system_maps_to_degraded(status_env) -> None:
    db, _, svc = status_env
    await SettingsRepo(db).set_flag("degraded_active", "true")
    dto, dash = await svc.status(7, refresh=True), await svc.dashboard(7, refresh=True)
    assert dto.copy_state is m.CopyState.DEGRADED and dto.copy_state is dash.copy_state
    _chk(dto, S.DEGRADED, R.SYSTEM_DEGRADED, M.REFRESH)


async def test_system_stale_and_unknown_are_not_ready(status_env) -> None:
    db, rt, svc = status_env
    hb = str(int(NOW.timestamp() * 1000) - 600_000)
    await SettingsRepo(db).set_flags({"ready": "true", "heartbeat_at": hb})
    _chk(await svc.status(7, refresh=True), S.STALE, R.SYSTEM_STALE)
    await SettingsRepo(db).set_flag("ready", "false")
    rt.ready = False
    _chk(await svc.status(7, refresh=True), S.STALE, R.SYSTEM_NOT_READY)


async def test_disconnected_and_unregistered_accounts_are_blocked(status_env) -> None:
    db, rt, svc = status_env
    await db.execute_write("UPDATE accounts SET enabled=0 WHERE id='tg-7'")
    _chk(await svc.status(7), S.BLOCKED, R.ACCOUNT_DISCONNECTED, M.OPEN_BOT, aster_state=A.BLOCKED)
    await db.execute_write("UPDATE accounts SET enabled=1 WHERE id='tg-7'")
    rt.registered.clear()
    _chk(await svc.status(7), S.BLOCKED, R.ACCOUNT_DISCONNECTED)
    _chk(await svc.status(8), S.BLOCKED, R.ACCOUNT_NOT_CONNECTED, M.OPEN_BOT, positions_count=None)


async def test_copy_blocked_matches_dashboard(status_env) -> None:
    db, _, svc = status_env
    await SettingsRepo(db).patch_policy("tg-7", enabled=False)
    dto, dash = await svc.status(7, refresh=True), await svc.dashboard(7, refresh=True)
    assert dto.copy_state is m.CopyState.BLOCKED and dto.copy_state is dash.copy_state
    _chk(dto, S.BLOCKED, R.COPY_BLOCKED, M.OPEN_BOT)


async def test_conservative_last_check_and_safe_facts(status_env) -> None:
    db, rt, svc = status_env
    rt.cached = rt.refreshed = (_pos(0), NOW - timedelta(seconds=5))
    await _seed_val(db, NOW - timedelta(seconds=50))
    dto = await svc.status(7, refresh=False)
    assert dto.last_check_at == NOW - timedelta(seconds=50) and dto.age_seconds == 50
    body = json.dumps(asdict(dto), default=str)
    assert USER_ADDR not in body and SIGNER_ADDR not in body
    assert all(
        w not in body.lower() for w in ("private", "secret", "nonce", "traceback", "client_order")
    )


async def test_auth_boundary_stays_fail_closed(status_env) -> None:
    _, _, svc = status_env
    with pytest.raises(m.AuthorizationError):
        await svc.status(999)
