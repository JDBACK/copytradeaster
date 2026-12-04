from __future__ import annotations

import json
from datetime import UTC, datetime

import pytest

from copytradeaster.application import models as m
from tests.conftest import auth_headers
from tests.unit.miniapp.conftest import MiniAppFake, post_json

AT = datetime(2026, 9, 3, 12, 0, tzinfo=UTC)
SIG = "0x" + "ab" * 65


@pytest.fixture
def fake_app() -> MiniAppFake:
    return MiniAppFake(
        builder_dto=m.AccountBuilderDTO(
            identity_source="builder",
            state=m.AccountBuilderState.VERIFIED,
            reason=m.AccountBuilderReason.NONE,
            remediation=None,
            account_masked="0x1111…1111",
            signer_masked="0x2222…2222",
            builder_address_masked="0x2576…6EF8",
            builder_name="copytradeaster",
            max_fee_rate="0.0001",
            permission=m.PermissionSummary(
                can_read=True,
                can_perp_trade=True,
                can_withdraw=False,
                whitelist_ok=True,
                checked_at=AT,
            ),
            agent_expires_at_ms=2_000_000_000_000,
            verified_at=AT,
            last_check_at=AT,
            age_seconds=0,
        )
    )


async def test_account_builder_requires_auth(client):
    status, body = await post_json(client, "account-builder", {}, user_id=None)
    assert status == 401 and body["error"] == "invalid_session"


async def test_account_builder_rejects_forged_signature(client, fake_app):
    status, _ = await post_json(
        client, "account-builder", {}, headers=auth_headers(777, token="123456:WRONG-TOKEN")
    )
    assert status == 401 and fake_app.builder_calls == []


async def test_account_builder_empty_body_is_refresh_false(client, fake_app):
    assert (await post_json(client, "account-builder", {}))[0] == 200
    assert fake_app.builder_calls == [(777, False)]


async def test_account_builder_exact_booleans_route_to_service(client, fake_app):
    assert (await post_json(client, "account-builder", {"refresh": True}))[0] == 200
    assert (await post_json(client, "account-builder", {"refresh": False}))[0] == 200
    assert fake_app.builder_calls == [(777, True), (777, False)]


@pytest.mark.parametrize(
    "payload",
    [
        {"refresh": "true"},
        {"refresh": 1},
        {"refresh": None},
        {"refresh": [True]},
        {"refresh": True, "account_id": "tg-777"},
        {"refresh": True, "force": True},
        {"refresh": True, "reauthorize": True},
        {"account_id": "tg-777"},
        {"extra": 1},
    ],
)
async def test_account_builder_rejects_non_boolean_and_forged_bodies(client, fake_app, payload):
    status, body = await post_json(client, "account-builder", payload)
    assert status == 400 and body["error"] == "invalid_input" and fake_app.builder_calls == []


async def test_account_builder_returns_exact_safe_dto(client):
    status, body = await post_json(client, "account-builder", {"refresh": True})
    assert status == 200
    ts = "2026-09-03T12:00:00+00:00"
    assert body == {
        "identity_source": "builder",
        "state": "verified",
        "reason": "none",
        "remediation": None,
        "account_masked": "0x1111…1111",
        "signer_masked": "0x2222…2222",
        "builder_address_masked": "0x2576…6EF8",
        "builder_name": "copytradeaster",
        "max_fee_rate": "0.0001",
        "permission": {
            "can_read": True,
            "can_perp_trade": True,
            "can_withdraw": False,
            "whitelist_ok": True,
            "checked_at": ts,
            "warning": None,
        },
        "agent_expires_at_ms": 2_000_000_000_000,
        "verified_at": ts,
        "last_check_at": ts,
        "age_seconds": 0,
    }
    for key in (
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
    ):
        assert key not in body
    assert "0x" + "11" * 20 not in json.dumps(body)


async def test_account_builder_maps_application_error_to_safe_code(client, fake_app):
    fake_app.fail_with = m.ApplicationError("boom-secret-must-not-leak")
    status, body = await post_json(client, "account-builder", {})
    assert status == 400 and "boom-secret-must-not-leak" not in json.dumps(body)


async def test_account_builder_maps_authorization_and_unavailable(client, fake_app):
    fake_app.fail_with = m.AuthorizationError("not yours")
    assert (await post_json(client, "account-builder", {}))[0] == 403
    fake_app.fail_with = m.ServiceUnavailableError("engine down")
    status, body = await post_json(client, "account-builder", {})
    assert status == 503 and "engine down" not in json.dumps(body)


async def test_account_builder_uses_telegram_identity(client, fake_app):
    assert (await post_json(client, "account-builder", {}, user_id=778))[0] == 200
    assert fake_app.builder_calls == [(778, False)]


async def test_reauthorize_prepare_requires_auth(client, fake_app):
    assert (await post_json(client, "builder/reauthorize-prepare", {}, user_id=None))[0] == 401
    assert fake_app.prepare_calls == []


async def test_reauthorize_prepare_rejects_client_fields_and_accepts_empty_body(client, fake_app):
    st, bad = await post_json(
        client,
        "builder/reauthorize-prepare",
        {"force": True, "builder": "0xevil", "max_fee_rate": "0.9999"},
    )
    assert st == 400 and bad["error"] == "invalid_input" and fake_app.prepare_calls == []

    st, body = await post_json(client, "builder/reauthorize-prepare", {})
    assert st == 200 and fake_app.prepare_calls == [777]
    assert body["pending_id"] == "reauth-test-1" and body["builder_name"] == "copytradeaster"
    dumped = json.dumps(body)
    assert "0xevil" not in dumped and "0.9999" not in dumped


@pytest.mark.parametrize(
    "payload",
    [
        {"pending_id": "reauth-1"},
        {"signature": "0xabc"},
        {"pending_id": "reauth-1", "signature": "0xabc", "builder": "0xevil"},
        {"pending_id": "", "signature": "0xabc"},
        {"pending_id": "reauth-1", "signature": ""},
        {"pending_id": 1, "signature": "0xabc"},
    ],
)
async def test_reauthorize_submit_requires_strict_body(client, fake_app, payload):
    assert (await post_json(client, "builder/reauthorize-submit", payload))[0] == 400
    assert fake_app.submit_calls == []


async def test_reauthorize_submit_routes_exact_fields(client, fake_app):
    st, body = await post_json(
        client, "builder/reauthorize-submit", {"pending_id": "reauth-test-1", "signature": SIG}
    )
    assert st == 200 and fake_app.submit_calls == [(777, "reauth-test-1", SIG)]
    assert body["paused"] is True and body["account_id"] == "tg-777"
    for key in ("private_key", "signature", "nonce", "traceback"):
        assert key not in body


@pytest.mark.parametrize(
    ("path", "payload", "attr", "err", "expected_status", "secret"),
    [
        (
            "builder/reauthorize-prepare",
            {},
            "fail_with",
            m.ServiceUnavailableError("engine down"),
            503,
            "engine down",
        ),
        (
            "builder/reauthorize-prepare",
            {},
            "fail_with",
            m.ApplicationError("boom-secret-must-not-leak"),
            400,
            "boom-secret-must-not-leak",
        ),
        (
            "builder/reauthorize-submit",
            {"pending_id": "reauth-test-1", "signature": SIG},
            "submit_fail_with",
            m.AuthorizationError("not yours"),
            403,
            None,
        ),
        (
            "builder/reauthorize-submit",
            {"pending_id": "reauth-test-1", "signature": SIG},
            "submit_fail_with",
            m.ServiceUnavailableError("engine down"),
            503,
            "engine down",
        ),
    ],
)
async def test_reauthorize_maps_safe_failures(
    client, fake_app, path, payload, attr, err, expected_status, secret
):
    setattr(fake_app, attr, err)
    status, body = await post_json(client, path, payload)
    assert status == expected_status
    if secret is not None:
        assert secret not in json.dumps(body)
