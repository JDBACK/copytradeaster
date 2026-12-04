from __future__ import annotations

import json
from datetime import UTC, datetime

import pytest

from copytradeaster.application import models as m
from tests.conftest import auth_headers
from tests.unit.miniapp.conftest import MiniAppFake, post_json

AT = datetime(2026, 9, 3, 12, 0, tzinfo=UTC)


@pytest.fixture
def fake_app() -> MiniAppFake:
    return MiniAppFake(
        status_dto=m.StatusDTO(
            state=m.StatusState.READY,
            system_state=m.SystemState.READY,
            copy_state=m.CopyState.PAUSED,
            aster_state=m.AsterState.OK,
            permissions_state=m.PermissionsState.VALID,
            account_masked="0xABC…DEF",
            signer_masked="0x111…222",
            positions_count=0,
            permissions=m.PermissionSummary(
                can_read=True,
                can_perp_trade=True,
                can_withdraw=False,
                whitelist_ok=True,
                checked_at=AT,
            ),
            snapshot_captured_at=AT,
            last_check_at=AT,
            age_seconds=5,
            reason=m.StatusReason.NONE,
            remediation=None,
        )
    )


async def test_status_requires_auth(client):
    st, body = await post_json(client, "status", {}, user_id=None)
    assert st == 401 and body["error"] == "invalid_session"


async def test_status_empty_body_is_refresh_false(client, fake_app):
    assert (await post_json(client, "status", {}))[0] == 200
    assert fake_app.status_calls == [(777, False)]


async def test_status_exact_booleans_route_to_service(client, fake_app):
    assert (await post_json(client, "status", {"refresh": True}))[0] == 200
    assert (await post_json(client, "status", {"refresh": False}))[0] == 200
    assert fake_app.status_calls == [(777, True), (777, False)]


@pytest.mark.parametrize(
    "payload",
    [
        {"refresh": "true"},
        {"refresh": "false"},
        {"refresh": 1},
        {"refresh": 0},
        {"refresh": None},
        {"refresh": [True]},
        {"refresh": {"value": True}},
        {"refresh": True, "account_id": "tg-777"},
        {"refresh": True, "user_id": 777},
        {"account_id": "tg-777"},
        {"extra": 1},
        [1, 2],
    ],
)
async def test_status_rejects_non_boolean_forged_and_non_object_bodies(client, fake_app, payload):
    st, body = await post_json(client, "status", payload)
    assert st == 400 and body["error"] == "invalid_input" and fake_app.status_calls == []


async def test_status_rejects_malformed_json(client, fake_app):
    resp = await client.post(
        "/miniapp/api/status",
        data="{not-json",
        headers={**auth_headers(), "Content-Type": "application/json"},
    )
    assert resp.status == 400 and (await resp.json())["error"] == "invalid_input"
    assert fake_app.status_calls == []


async def test_status_returns_exact_safe_dto(client):
    st, body = await post_json(client, "status", {"refresh": True})
    assert st == 200
    ts = "2026-09-03T12:00:00+00:00"
    assert body == {
        "state": "ready",
        "system_state": "ready",
        "copy_state": "paused",
        "aster_state": "ok",
        "permissions_state": "valid",
        "account_masked": "0xABC…DEF",
        "signer_masked": "0x111…222",
        "positions_count": 0,
        "permissions": {
            "can_read": True,
            "can_perp_trade": True,
            "can_withdraw": False,
            "whitelist_ok": True,
            "checked_at": ts,
            "warning": None,
        },
        "snapshot_captured_at": ts,
        "last_check_at": ts,
        "age_seconds": 5,
        "reason": "none",
        "remediation": None,
        "builder_verified": False,
    }
    for key in (
        "message",
        "aster_connected",
        "last_refresh_at",
        "account_id",
        "command_key",
        "client_order_id",
        "private_key",
        "signature",
        "nonce",
        "payload",
        "traceback",
    ):
        assert key not in body


async def test_status_maps_application_error_to_safe_code(client, fake_app):
    fake_app.fail_with = m.ApplicationError("boom-secret-must-not-leak")
    st, body = await post_json(client, "status", {})
    assert st == 400 and body["error"] == "application_error"
    assert "boom-secret-must-not-leak" not in json.dumps(body)


async def test_status_maps_authorization_and_unavailable(client, fake_app):
    fake_app.fail_with = m.AuthorizationError("not yours")
    assert (await post_json(client, "status", {}))[0] == 403
    fake_app.fail_with = m.ServiceUnavailableError("engine down")
    st, body = await post_json(client, "status", {})
    assert st == 503 and "engine down" not in json.dumps(body)
