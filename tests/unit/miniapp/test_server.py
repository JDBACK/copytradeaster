from __future__ import annotations

import time
from datetime import UTC, datetime
from decimal import Decimal

import pytest

from copytradeaster.application import models as m
from copytradeaster.onboarding.errors import OnboardingErrorCode
from tests.conftest import BOT_TOKEN, auth_headers, make_init_data, make_settings
from tests.unit.miniapp.conftest import miniapp_client, post_json


async def test_session_rejects_missing_or_bad_init_data(client, fake_app):
    assert (await post_json(client, "session", user_id=None))[0] == 401
    assert (await post_json(client, "session", headers={"X-Telegram-Init-Data": "hash=deadbeef"}))[
        0
    ] == 401
    assert fake_app.user_id_seen is None


async def test_session_verifies_init_data_and_derives_user_id(client, fake_app):
    st, body = await post_json(client, "session")
    assert st == 200 and fake_app.user_id_seen == 777
    assert (body["access_state"], body["environment"]) == ("approved", "testnet")


@pytest.mark.parametrize(
    "init_data",
    [
        pytest.param(make_init_data("999:OTHER-TOKEN", 777), id="wrong_token"),
        pytest.param(
            make_init_data(BOT_TOKEN, 777, auth_date=int(time.time()) - 2 * 86_400), id="stale"
        ),
        pytest.param(
            make_init_data(BOT_TOKEN, 777, auth_date=int(time.time()) + 3600), id="future"
        ),
    ],
)
async def test_session_rejects_invalid_signed_init_data(client, fake_app, init_data):
    st, _ = await post_json(client, "session", headers={"X-Telegram-Init-Data": init_data})
    assert st == 401 and fake_app.user_id_seen is None


async def test_dev_header_ignored_when_flag_off(client, fake_app):
    st, _ = await post_json(client, "session", headers={"X-Dev-User-Id": "777"})
    assert st == 401 and fake_app.user_id_seen is None


async def test_dev_session_accepts_declared_user_on_testnet(fake_app):
    cfg = make_settings(miniapp_dev_unsigned=True, miniapp_dev_user_id=777)
    async with miniapp_client(cfg, fake_app) as c:
        st, _ = await post_json(c, "session", headers={"X-Dev-User-Id": "777"})
        assert st == 200 and fake_app.user_id_seen == 777


async def test_dev_session_rejects_other_user_and_mainnet_base(fake_app):
    cfg = make_settings(miniapp_dev_unsigned=True, miniapp_dev_user_id=777)
    async with miniapp_client(cfg, fake_app) as c:
        assert (await post_json(c, "session", headers={"X-Dev-User-Id": "666"}))[0] == 401

    mainnet = make_settings(
        trading_chain_id=1666,
        rest_base_url="https://fapi.asterdex.com",
        ws_user_base="wss://fstream.asterdex.com/ws",
        allow_mainnet=True,
        testnet_ip_whitelist_override=False,
    ).model_copy(update={"miniapp_dev_unsigned": True, "miniapp_dev_user_id": 777})
    async with miniapp_client(mainnet, fake_app) as c:
        assert (await post_json(c, "session", headers={"X-Dev-User-Id": "777"}))[0] == 401
        assert fake_app.user_id_seen is None


@pytest.mark.parametrize(
    ("path", "payload", "attr"),
    [
        pytest.param("builder/prepare", {"user_address": "0xABC"}, "prepare_calls", id="prepare"),
        pytest.param("dashboard", None, "dashboard_calls", id="dashboard"),
        pytest.param("activity", {"filter": "trade"}, "activity_calls", id="activity"),
        pytest.param("notifications", None, "notifications_calls", id="notifications"),
        pytest.param(
            "notifications/enabled", {"enabled": True}, "set_notifications_calls", id="notif_set"
        ),
    ],
)
async def test_authenticated_endpoints_reject_missing_auth(client, fake_app, path, payload, attr):
    assert (await post_json(client, path, payload, user_id=None))[0] == 401
    assert getattr(fake_app, attr) == []


async def test_builder_prepare_passes_address_and_returns_dto(client, fake_app):
    st, body = await post_json(client, "builder/prepare", {"user_address": "0xABC"})
    assert (
        st == 200 and fake_app.prepare_calls == [(777, "0xABC")] and body["pending_id"] == "pid-1"
    )


async def test_builder_prepare_maps_typed_onboarding_code(client, fake_app):
    fake_app.fail_with = m.OnboardingApplicationError(OnboardingErrorCode.OWNER_CONFLICT)
    st, body = await post_json(client, "builder/prepare", {"user_address": "0xABC"})
    assert st == 400 and body["error"] == "owner_conflict"
    assert "уже есть подключённый" in body["message"] or body["message"]


async def test_builder_submit_unclassified_error_is_503(client, fake_app):
    fake_app.submit_fail_with = RuntimeError("boom")
    st, body = await post_json(client, "builder/submit", {"pending_id": "p", "signature": "0xsig"})
    assert st == 503 and body["error"] == "service_unavailable"


async def test_builder_submit_success_returns_dto(client, fake_app):
    st, body = await post_json(
        client, "builder/submit", {"pending_id": "pid-9", "signature": "0xdeadbeef"}
    )
    assert st == 200 and fake_app.submit_calls == [(777, "pid-9", "0xdeadbeef")]
    assert body["paused"] is True and body["account_id"] == "tg-777"


async def test_malformed_json_body_is_400(client):
    resp = await client.post(
        "/miniapp/api/builder/prepare",
        data="not-json",
        headers={**auth_headers(), "Content-Type": "application/json"},
    )
    assert resp.status == 400


async def test_dashboard_serializes_decimal_datetime_and_enum(client, fake_app):
    st, body = await post_json(client, "dashboard")
    assert st == 200 and fake_app.dashboard_calls == [777]
    assert (body["risk_percent"], body["copy_state"], body["system_state"]) == (
        "1.5",
        "paused",
        "ready",
    )
    assert body["updated_at"].startswith("2026-08-31T12:41")


async def test_positions_endpoint_serializes_safe_dto(client, fake_app):
    fake_app.positions_dto = m.PositionPageDTO(
        positions=(
            m.PositionSummaryDTO(
                symbol="BTCUSDT",
                side=m.PositionSide.LONG,
                qty=Decimal("0.002"),
                entry_price=Decimal("60000.0"),
                mark_price=Decimal("61000.0"),
                unrealized_profit=Decimal("2.0"),
                leverage=200,
                protection_state=m.PositionProtectionState.PROTECTED,
                stop_price=Decimal("59000.0"),
                take_profit_price=Decimal("65000.0"),
                risk_to_stop_usdt=Decimal("2.002"),
            ),
        ),
        count=1,
        system_state=m.SystemState.READY,
        snapshot_captured_at=datetime.now(tz=UTC),
        is_stale=False,
    )
    st, data = await post_json(client, "positions")
    assert st == 200 and data["count"] == 1 and fake_app.positions_calls == [777]
    p = data["positions"][0]
    assert (p["symbol"], p["side"], p["qty"], p["protection_state"], p["risk_to_stop_usdt"]) == (
        "BTCUSDT",
        "LONG",
        "0.002",
        "protected",
        "2.002",
    )


async def test_pause_returns_dashboard(client, fake_app):
    st, body = await post_json(client, "pause")
    assert st == 200 and fake_app.pause_calls == [777] and body["copy_state"] == "paused"


async def test_resume_without_confirmation_maps_confirmation_expired(client, fake_app):
    fake_app.resume_fail_with = m.ConfirmationExpiredError("confirmation required")
    st, body = await post_json(client, "resume", {})
    assert st == 409 and body["error"] == "confirmation_expired"


async def test_resume_with_confirmation_returns_dashboard(client, fake_app):
    conf = {
        "token": "tok-9",
        "action": "resume",
        "account_id": "tg-777",
        "expires_at": "2026-08-31T13:00:00+00:00",
    }
    st, body = await post_json(client, "resume", {"confirmation": conf})
    assert st == 200 and body["account_id"] == "tg-777" and len(fake_app.resume_calls) == 1
    assert fake_app.resume_calls[0][1] is not None and fake_app.resume_calls[0][1].token == "tok-9"


async def test_resume_with_malformed_confirmation_is_400(client, fake_app):
    assert (await post_json(client, "resume", {"confirmation": {"token": ""}}))[0] == 400
    assert fake_app.resume_calls == []


async def test_confirmation_begin_and_confirm_roundtrip(client, fake_app):
    st, body = await post_json(client, "confirmation/begin", {"action": "resume"})
    assert st == 200 and fake_app.begin_calls == [(777, m.ConfirmationAction.RESUME)]
    assert body["token"] == "tok-1" and body["action"] == "resume"
    assert body["expires_at"].startswith("2026-08-31T13:00")

    st, payload = await post_json(client, "confirmation/confirm", {"confirmation": body})
    assert st == 200 and payload["copy_state"] == "paused" and len(fake_app.confirm_calls) == 1


async def test_confirmation_begin_rejects_forbidden_action(client, fake_app):
    assert (await post_json(client, "confirmation/begin", {"action": "global_emergency"}))[0] == 403
    assert fake_app.begin_calls == []


async def test_static_index_is_served_before_the_static_mount(tmp_path, fake_app):
    (tmp_path / "index.html").write_text("<html>aster-copy</html>", encoding="utf-8")
    async with miniapp_client(make_settings(miniapp_static_dir=tmp_path), fake_app) as c:
        for path in ("/miniapp/", "/miniapp"):
            resp = await c.get(path)
            assert resp.status == 200 and "aster-copy" in await resp.text()
        assert (await c.get("/miniapp/assets/none.js")).status == 404


async def test_builder_recover_route(client, fake_app):
    st, body = await post_json(client, "builder/recover", {})
    assert st == 200 and fake_app.user_id_seen == 777
    assert body["connection_state"] == "connected" and body["account_connected"] is True


async def test_builder_resume_attempt_route_uses_authenticated_user(client, fake_app):
    assert (await post_json(client, "builder/resume-attempt", {"pending_id": "forged"}))[0] == 400
    assert fake_app.resume_attempt_calls == []
    st, body = await post_json(client, "builder/resume-attempt", {})
    assert st == 200 and body["account_id"] == "tg-777" and fake_app.resume_attempt_calls == [777]
    assert fake_app.submit_calls[-1] == (777, "server-owned", "")


async def test_security_headers_and_cache_control(tmp_path, fake_app):
    (tmp_path / "index.html").write_text("<html>aster-copy</html>", encoding="utf-8")
    assets = tmp_path / "assets"
    assets.mkdir()
    (assets / "app.1234.js").write_text("console.log(1)", encoding="utf-8")

    async with miniapp_client(make_settings(miniapp_static_dir=tmp_path), fake_app) as c:
        resp = await c.get("/miniapp/")
        assert resp.status == 200 and resp.headers.get("X-Content-Type-Options") == "nosniff"
        assert resp.headers.get("Referrer-Policy") == "no-referrer"
        assert "camera=()" in resp.headers.get("Permissions-Policy", "")
        assert resp.headers.get("Cross-Origin-Resource-Policy") == "same-origin"
        assert "no-store" in resp.headers.get("Cache-Control", "")
        assert resp.headers.get("Pragma") == "no-cache"
        csp = resp.headers.get("Content-Security-Policy", "")
        assert all(
            s in csp
            for s in ("frame-ancestors", "https://web.telegram.org", "https://telegram.org")
        )

        asset = await c.get("/miniapp/assets/app.1234.js")
        assert asset.status == 200 and asset.headers.get("X-Content-Type-Options") == "nosniff"
        assert "immutable" in asset.headers.get("Cache-Control", "")


async def test_client_log_sanitizes_input(client):
    st, body = await post_json(
        client,
        "client-log",
        {
            "level": "ERROR",
            "event": "prepare_failed",
            "code": "BAD\nCODE\r\t123",
            "detail": "SOME\nDETAIL\x00456",
        },
    )
    assert st == 200 and body["ok"] is True


async def test_activity_endpoint_serializes_safe_dto(client, fake_app):
    fake_app.activity_dto = m.ActivityPage(
        items=(
            m.ActivityItem(
                m.ActivityCategory.TRADE,
                "Открыта позиция BTCUSDT",
                m.ActivityStatus.COMPLETED,
                "BTCUSDT",
                datetime(2026, 8, 31, 12, 41, tzinfo=UTC),
                None,
                None,
            ),
            m.ActivityItem(
                m.ActivityCategory.SYSTEM,
                "Плечо подготовлено: 200× · BTCUSDT",
                m.ActivityStatus.FAILED,
                "BTCUSDT",
                datetime(2026, 8, 31, 12, 40, tzinfo=UTC),
                None,
                "Проверьте фактические позиции.",
            ),
        ),
        page=0,
        has_previous=False,
        has_next=False,
        filter=m.ActivityFilter.ALL,
    )
    st, data = await post_json(client, "activity")
    assert (
        st == 200
        and data["filter"] == "all"
        and data["has_next"] is False
        and len(data["items"]) == 2
    )
    assert (
        data["items"][0]["title"],
        data["items"][0]["status"],
        data["items"][0]["category"],
        data["items"][0]["symbol"],
    ) == ("Открыта позиция BTCUSDT", "completed", "trade", "BTCUSDT")
    assert (
        data["items"][1]["status"] == "failed"
        and data["items"][1]["remediation"] == "Проверьте фактические позиции."
    )
    for item in data["items"]:
        for key in (
            "command_key",
            "client_order_id",
            "account_id",
            "payload",
            "address",
            "nonce",
            "private_key",
        ):
            assert key not in item
    assert fake_app.activity_calls == [(777, 0, "all")]


async def test_activity_endpoint_passes_page_and_filter(client, fake_app):
    assert (await post_json(client, "activity", {"page": 2, "filter": "trade"}))[0] == 200
    assert fake_app.activity_calls == [(777, 2, "trade")]


@pytest.mark.parametrize(
    "payload",
    [pytest.param({"filter": "bogus"}, id="bad_filter"), pytest.param({"page": -3}, id="neg_page")],
)
async def test_activity_endpoint_rejects_invalid_params(client, fake_app, payload):
    assert (await post_json(client, "activity", payload))[
        0
    ] == 400 and fake_app.activity_calls == []


async def test_activity_endpoint_serializes_pending_age(client, fake_app):
    fake_app.activity_dto = m.ActivityPage(
        items=(
            m.ActivityItem(
                m.ActivityCategory.TRADE,
                "Открыта позиция SOLUSDT",
                m.ActivityStatus.PENDING,
                "SOLUSDT",
                datetime(2026, 8, 31, 12, 39, tzinfo=UTC),
                42,
                None,
            ),
        ),
        page=0,
        has_previous=False,
        has_next=False,
        filter=m.ActivityFilter.TRADE,
    )
    st, data = await post_json(client, "activity", {"filter": "trade"})
    assert st == 200 and data["filter"] == "trade"
    assert data["items"][0]["status"] == "pending" and data["items"][0]["pending_age"] == 42


async def test_notifications_endpoint_serializes_safe_dto(client, fake_app):
    fake_app.notifications_dto = m.NotificationSettingsDTO(
        enabled=True, last_delivery_at=datetime(2026, 9, 1, 21, 5, tzinfo=UTC), pending=2, failed=1
    )
    st, data = await post_json(client, "notifications")
    assert st == 200 and fake_app.notifications_calls == [777]
    assert data["enabled"] is True and data["last_delivery_at"].startswith("2026-09-01T21:05")
    assert (data["pending"], data["failed"]) == (2, 1)
    for key in (
        "chat_id",
        "account_id",
        "payload",
        "last_error",
        "text",
        "event_key",
        "attempts",
        "lease",
        "worker",
    ):
        assert key not in data


async def test_notifications_set_passes_real_boolean_and_returns_fresh_dto(client, fake_app):
    s1, b1 = await post_json(client, "notifications/enabled", {"enabled": True})
    s2, b2 = await post_json(client, "notifications/enabled", {"enabled": False})
    assert (s1, b1["enabled"], s2, b2["enabled"]) == (200, True, 200, False)
    assert fake_app.set_notifications_calls == [(777, True), (777, False)]


@pytest.mark.parametrize(
    "payload",
    [
        {},
        {"enabled": None},
        {"enabled": "true"},
        {"enabled": "false"},
        {"enabled": 1},
        {"enabled": 0},
        {"enabled": [True]},
        {"enabled": {"value": True}},
    ],
)
async def test_notifications_set_rejects_non_boolean_input(client, fake_app, payload):
    st, body = await post_json(client, "notifications/enabled", payload)
    assert st == 400 and body["error"] == "invalid_input" and fake_app.set_notifications_calls == []


async def test_notifications_set_rejects_malformed_body(client, fake_app):
    resp = await client.post(
        "/miniapp/api/notifications/enabled",
        data="not-json",
        headers={**auth_headers(), "Content-Type": "application/json"},
    )
    assert resp.status == 400 and fake_app.set_notifications_calls == []


async def test_notifications_set_maps_typed_application_errors(client, fake_app):
    fake_app.set_notifications_fail_with = m.ValidationError("notification setting is invalid")
    st1, b1 = await post_json(client, "notifications/enabled", {"enabled": True})
    assert st1 == 400 and b1["error"] == "invalid_input"
    fake_app.set_notifications_fail_with = m.ServiceUnavailableError("db down")
    st2, b2 = await post_json(client, "notifications/enabled", {"enabled": True})
    assert st2 == 503 and b2["error"] == "service_unavailable"


async def test_notifications_read_maps_service_unavailable(client, fake_app):
    fake_app.fail_with = m.ServiceUnavailableError("db down")
    assert (await post_json(client, "notifications"))[0] == 503
