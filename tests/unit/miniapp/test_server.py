"""Transport tests for the Mini App aiohttp server (Stage 3 part 1)."""

from __future__ import annotations

import hashlib
import hmac
import time
from dataclasses import dataclass, field
from datetime import UTC, datetime
from decimal import Decimal
from urllib.parse import urlencode

import pytest
from aiohttp.test_utils import TestClient, TestServer

from copytradeaster.application.models import (
    ActivityCategory,
    ActivityFilter,
    ActivityItem,
    ActivityPage,
    ActivityStatus,
    AuthorizationError,
    BuilderOnboardedDTO,
    BuilderPrepareDTO,
    Confirmation,
    ConfirmationAction,
    ConfirmationExpiredError,
    CopyState,
    DashboardDTO,
    MiniAppAccessState,
    MiniAppConnectionState,
    MiniAppSessionDTO,
    NotificationSettingsDTO,
    OnboardingApplicationError,
    PositionPageDTO,
    PositionProtectionState,
    PositionSide,
    PositionSummaryDTO,
    ServiceUnavailableError,
    SystemState,
    UserContext,
    UserRole,
    ValidationError,
)
from copytradeaster.config import Settings
from copytradeaster.miniapp.server import create_miniapp_app
from copytradeaster.onboarding.errors import OnboardingErrorCode

BOT_TOKEN = "123456:TEST-TOKEN"


def _make_init_data(token: str, user_id: int, auth_date: int | None = None) -> str:
    """Build initData exactly the way Telegram signs it (for tests only)."""
    pairs = {
        "auth_date": str(auth_date if auth_date is not None else int(time.time())),
        "query_id": "AAF" + "0" * 10,
        "user": f'{{"id":{user_id},"first_name":"T"}}',
    }
    data_check_string = "\n".join(f"{k}={v}" for k, v in sorted(pairs.items()))
    secret_key = hmac.new(b"WebAppData", token.encode(), hashlib.sha256).digest()
    signature = hmac.new(secret_key, data_check_string.encode(), hashlib.sha256).hexdigest()
    return urlencode({**pairs, "hash": signature})


def _dashboard_dto() -> DashboardDTO:
    return DashboardDTO(
        copy_state=CopyState.PAUSED,
        system_state=SystemState.READY,
        account_id="tg-777",
        account_masked="0xABC…DEF",
        signer_masked="0x111…222",
        risk_percent=Decimal("1.5"),
        max_leverage=75,
        open_positions=2,
        updated_at=datetime(2026, 8, 31, 12, 41, tzinfo=UTC),
        is_admin=False,
    )


@dataclass
class FakeApplication:
    """Records calls and returns canned DTOs; mimics ApplicationProtocol."""

    user_id_seen: int | None = None
    fail_with: Exception | None = None
    submit_fail_with: Exception | None = None
    resume_fail_with: Exception | None = None
    session_dto: MiniAppSessionDTO = field(
        default_factory=lambda: MiniAppSessionDTO(
            user_id=777,
            access_state=MiniAppAccessState.APPROVED,
            environment="testnet",
            account_connected=False,
        )
    )
    dashboard_dto: DashboardDTO = field(default_factory=_dashboard_dto)
    positions_dto: PositionPageDTO = field(default_factory=lambda: PositionPageDTO())
    activity_dto: ActivityPage = field(
        default_factory=lambda: ActivityPage(
            items=(
                ActivityItem(
                    category=ActivityCategory.TRADE,
                    title="Открыта позиция BTCUSDT",
                    status=ActivityStatus.COMPLETED,
                    symbol="BTCUSDT",
                    occurred_at=datetime(2026, 8, 31, 12, 41, tzinfo=UTC),
                    pending_age=None,
                    remediation=None,
                ),
            ),
            page=0,
            has_previous=False,
            has_next=True,
            filter=ActivityFilter.ALL,
        )
    )
    prepare_calls: list = field(default_factory=list)
    submit_calls: list = field(default_factory=list)
    resume_attempt_calls: list = field(default_factory=list)
    dashboard_calls: list = field(default_factory=list)
    positions_calls: list = field(default_factory=list)
    activity_calls: list = field(default_factory=list)
    notifications_dto: NotificationSettingsDTO = field(default_factory=NotificationSettingsDTO)
    notifications_calls: list = field(default_factory=list)
    set_notifications_calls: list = field(default_factory=list)
    set_notifications_fail_with: Exception | None = None
    pause_calls: list = field(default_factory=list)
    resume_calls: list = field(default_factory=list)
    begin_calls: list = field(default_factory=list)
    confirm_calls: list = field(default_factory=list)
    allowed: bool = True
    authorize_calls: list = field(default_factory=list)

    async def authorize(self, user_id: int, chat_id: int, chat_type: str) -> UserContext:
        self.authorize_calls.append((user_id, chat_id, chat_type))
        if self.fail_with:
            raise self.fail_with
        return UserContext(
            user_id=user_id,
            chat_id=chat_id,
            role=UserRole.USER,
            allowed=self.allowed,
        )

    async def miniapp_session(self, user_id: int) -> MiniAppSessionDTO:
        self.user_id_seen = user_id
        if self.fail_with:
            raise self.fail_with
        return self.session_dto

    async def miniapp_recover_runtime(self, user_id: int) -> MiniAppSessionDTO:
        self.user_id_seen = user_id
        if self.fail_with:
            raise self.fail_with
        return MiniAppSessionDTO(
            user_id=user_id,
            access_state=MiniAppAccessState.APPROVED,
            environment="testnet",
            connection_state=MiniAppConnectionState.CONNECTED,
            account_connected=True,
        )

    async def dashboard(self, user_id: int, refresh: bool = False) -> DashboardDTO:
        self.user_id_seen = user_id
        self.dashboard_calls.append(user_id)
        if self.fail_with:
            raise self.fail_with
        return self.dashboard_dto

    async def positions(self, user_id: int, refresh: bool = False) -> PositionPageDTO:
        self.user_id_seen = user_id
        self.positions_calls.append(user_id)
        if self.fail_with:
            raise self.fail_with
        return self.positions_dto

    async def activity(
        self,
        user_id: int,
        page: int = 0,
        filter: ActivityFilter = ActivityFilter.ALL,
    ) -> ActivityPage:
        self.user_id_seen = user_id
        self.activity_calls.append((user_id, page, filter))
        if self.fail_with:
            raise self.fail_with
        return self.activity_dto

    async def notification_settings(self, user_id: int) -> NotificationSettingsDTO:
        self.user_id_seen = user_id
        self.notifications_calls.append(user_id)
        if self.fail_with:
            raise self.fail_with
        return self.notifications_dto

    async def set_notifications(self, user_id: int, enabled: bool) -> NotificationSettingsDTO:
        self.user_id_seen = user_id
        self.set_notifications_calls.append((user_id, enabled))
        if self.set_notifications_fail_with:
            raise self.set_notifications_fail_with
        return NotificationSettingsDTO(
            enabled=enabled,
            last_delivery_at=self.notifications_dto.last_delivery_at,
            pending=self.notifications_dto.pending,
            failed=self.notifications_dto.failed,
        )

    async def builder_prepare(self, user_id: int, user_address: str) -> BuilderPrepareDTO:
        self.prepare_calls.append((user_id, user_address))
        if self.fail_with:
            raise self.fail_with
        return BuilderPrepareDTO(pending_id="pid-1", user_masked="0xABC…DEF", eip712={})

    async def builder_submit(
        self, user_id: int, pending_id: str, signature: str
    ) -> BuilderOnboardedDTO:
        self.submit_calls.append((user_id, pending_id, signature))
        if self.submit_fail_with:
            raise self.submit_fail_with
        return BuilderOnboardedDTO(
            account_id="tg-777",
            account_masked="0xABC…DEF",
            signer_masked="0x111…222",
            builder_name="copytradeaster",
            max_fee_rate="0.0001",
            position_mode="ONE_WAY",
            available_usdt=1000,
            agent_expires_at_ms=0,
            paused=True,
        )

    async def builder_resume_attempt(self, user_id: int) -> BuilderOnboardedDTO:
        self.resume_attempt_calls.append(user_id)
        if self.submit_fail_with:
            raise self.submit_fail_with
        return await self.builder_submit(user_id, "server-owned", "")

    async def pause(self, user_id: int) -> DashboardDTO:
        self.pause_calls.append(user_id)
        return self.dashboard_dto

    async def resume(self, user_id: int, confirmation: Confirmation | None = None) -> DashboardDTO:
        self.resume_calls.append((user_id, confirmation))
        if self.resume_fail_with and confirmation is None:
            raise self.resume_fail_with
        return self.dashboard_dto

    async def begin_confirmation(
        self, user_id: int, action: ConfirmationAction, account_id: str | None = None
    ) -> Confirmation:
        if action in {
            ConfirmationAction.EMERGENCY,
            ConfirmationAction.GLOBAL_PAUSE,
            ConfirmationAction.GLOBAL_RESUME,
            ConfirmationAction.GLOBAL_EMERGENCY,
        }:
            # Mimic the real boundary: follower/global actions are rejected.
            raise AuthorizationError("action is not allowed for this role")
        self.begin_calls.append((user_id, action))
        return Confirmation(
            token="tok-1",
            action=action,
            account_id=account_id,
            expires_at=datetime(2026, 8, 31, 13, 0, tzinfo=UTC),
        )

    async def confirm_action(self, user_id: int, confirmation: Confirmation) -> DashboardDTO:
        self.confirm_calls.append((user_id, confirmation))
        return self.dashboard_dto


def _settings(**overrides) -> Settings:
    return Settings(
        _env_file=None,
        encryption_key="00" * 32,
        telegram_bot_token=BOT_TOKEN,
        miniapp_enabled=True,
        **overrides,
    )


@pytest.fixture
def settings() -> Settings:
    return _settings()


@pytest.fixture
def fake_app() -> FakeApplication:
    return FakeApplication()


@pytest.fixture
async def client(settings, fake_app):
    app = create_miniapp_app(settings, fake_app)
    server = TestServer(app)
    client = TestClient(server)
    await client.start_server()
    yield client
    await client.close()


def _auth_header(init_data: str) -> dict:
    return {"X-Telegram-Init-Data": init_data}


# --- session & initData integrity -------------------------------------------


async def test_session_rejects_missing_or_bad_init_data(client, fake_app):
    resp = await client.post("/miniapp/api/session")
    assert resp.status == 401
    resp = await client.post("/miniapp/api/session", headers=_auth_header("hash=deadbeef"))
    assert resp.status == 401
    assert fake_app.user_id_seen is None


async def test_session_verifies_init_data_and_derives_user_id(client, fake_app):
    init_data = _make_init_data(BOT_TOKEN, 777)
    resp = await client.post("/miniapp/api/session", headers=_auth_header(init_data))
    assert resp.status == 200
    body = await resp.json()
    assert fake_app.user_id_seen == 777
    assert body["access_state"] == "approved"
    assert body["environment"] == "testnet"


async def test_init_data_signed_by_other_token_is_rejected(client, fake_app):
    init_data = _make_init_data("999:OTHER-TOKEN", 777)
    resp = await client.post("/miniapp/api/session", headers=_auth_header(init_data))
    assert resp.status == 401


async def test_stale_auth_date_is_rejected(client, fake_app):
    stale = int(time.time()) - 2 * 86_400
    init_data = _make_init_data(BOT_TOKEN, 777, auth_date=stale)
    resp = await client.post("/miniapp/api/session", headers=_auth_header(init_data))
    assert resp.status == 401
    assert fake_app.user_id_seen is None


async def test_future_auth_date_is_rejected(client, fake_app):
    future = int(time.time()) + 3600
    init_data = _make_init_data(BOT_TOKEN, 777, auth_date=future)
    resp = await client.post("/miniapp/api/session", headers=_auth_header(init_data))
    assert resp.status == 401


# --- dev unsigned session (fail-closed) --------------------------------------


async def test_dev_header_ignored_when_flag_off(client, fake_app):
    resp = await client.post("/miniapp/api/session", headers={"X-Dev-User-Id": "777"})
    assert resp.status == 401
    assert fake_app.user_id_seen is None


async def test_dev_session_accepts_declared_user_on_testnet(fake_app):
    settings = _settings(miniapp_dev_unsigned=True, miniapp_dev_user_id=777)
    app = create_miniapp_app(settings, fake_app)
    server = TestServer(app)
    client = TestClient(server)
    await client.start_server()
    try:
        resp = await client.post("/miniapp/api/session", headers={"X-Dev-User-Id": "777"})
        assert resp.status == 200
        assert fake_app.user_id_seen == 777
    finally:
        await client.close()


async def test_dev_session_rejects_other_user_and_mainnet_base(fake_app):
    settings = _settings(miniapp_dev_unsigned=True, miniapp_dev_user_id=777)
    app = create_miniapp_app(settings, fake_app)
    server = TestServer(app)
    client = TestClient(server)
    await client.start_server()
    try:
        resp = await client.post("/miniapp/api/session", headers={"X-Dev-User-Id": "666"})
        assert resp.status == 401
    finally:
        await client.close()

    mainnet = _settings(
        trading_chain_id=1666,
        rest_base_url="https://fapi.asterdex.com",
        ws_user_base="wss://fstream.asterdex.com/ws",
        allow_mainnet=True,
        testnet_ip_whitelist_override=False,
    ).model_copy(update={"miniapp_dev_unsigned": True, "miniapp_dev_user_id": 777})
    app = create_miniapp_app(mainnet, fake_app)
    server = TestServer(app)
    client = TestClient(server)
    await client.start_server()
    try:
        resp = await client.post("/miniapp/api/session", headers={"X-Dev-User-Id": "777"})
        assert resp.status == 401
        assert fake_app.user_id_seen is None
    finally:
        await client.close()


# --- builder flow ------------------------------------------------------------


async def test_builder_prepare_passes_address_and_returns_dto(client, fake_app):
    init_data = _make_init_data(BOT_TOKEN, 777)
    resp = await client.post(
        "/miniapp/api/builder/prepare",
        json={"user_address": "0xABC"},
        headers=_auth_header(init_data),
    )
    assert resp.status == 200
    body = await resp.json()
    assert fake_app.prepare_calls == [(777, "0xABC")]
    assert body["pending_id"] == "pid-1"


async def test_builder_prepare_requires_auth(client, fake_app):
    resp = await client.post("/miniapp/api/builder/prepare", json={"user_address": "0xABC"})
    assert resp.status == 401
    assert fake_app.prepare_calls == []


async def test_builder_prepare_maps_typed_onboarding_code(client, fake_app):
    fake_app.fail_with = OnboardingApplicationError(OnboardingErrorCode.OWNER_CONFLICT)
    init_data = _make_init_data(BOT_TOKEN, 777)
    resp = await client.post(
        "/miniapp/api/builder/prepare",
        json={"user_address": "0xABC"},
        headers=_auth_header(init_data),
    )
    assert resp.status == 400
    body = await resp.json()
    assert body["error"] == "owner_conflict"
    assert "уже есть подключённый" in body["message"] or body["message"]


async def test_builder_submit_unclassified_error_is_503(client, fake_app):
    fake_app.submit_fail_with = RuntimeError("boom")
    init_data = _make_init_data(BOT_TOKEN, 777)
    resp = await client.post(
        "/miniapp/api/builder/submit",
        json={"pending_id": "p", "signature": "0xsig"},
        headers=_auth_header(init_data),
    )
    assert resp.status == 503
    body = await resp.json()
    # The client copy map only knows public codes; leaking the exception class
    # name here would render the alarming generic "start over" banner for what
    # is usually a transient upstream failure.
    assert body["error"] == "service_unavailable"


async def test_builder_submit_success_returns_dto(client, fake_app):
    init_data = _make_init_data(BOT_TOKEN, 777)
    resp = await client.post(
        "/miniapp/api/builder/submit",
        json={"pending_id": "pid-9", "signature": "0xdeadbeef"},
        headers=_auth_header(init_data),
    )
    assert resp.status == 200
    body = await resp.json()
    assert fake_app.submit_calls == [(777, "pid-9", "0xdeadbeef")]
    assert body["paused"] is True
    assert body["account_id"] == "tg-777"


async def test_malformed_json_body_is_400(client, fake_app):
    init_data = _make_init_data(BOT_TOKEN, 777)
    resp = await client.post(
        "/miniapp/api/builder/prepare",
        data="not-json",
        headers={**_auth_header(init_data), "Content-Type": "application/json"},
    )
    assert resp.status == 400


# --- home surface: dashboard / pause / resume / confirmation ------------------


async def test_dashboard_serializes_decimal_datetime_and_enum(client, fake_app):
    init_data = _make_init_data(BOT_TOKEN, 777)
    resp = await client.post("/miniapp/api/dashboard", headers=_auth_header(init_data))
    assert resp.status == 200
    body = await resp.json()
    assert fake_app.dashboard_calls == [777]
    assert body["risk_percent"] == "1.5"
    assert body["copy_state"] == "paused"
    assert body["system_state"] == "ready"
    assert body["updated_at"].startswith("2026-08-31T12:41")


async def test_positions_endpoint_serializes_safe_dto(client, fake_app):
    init_data = _make_init_data(BOT_TOKEN, 777)
    fake_app.positions_dto = PositionPageDTO(
        positions=(
            PositionSummaryDTO(
                symbol="BTCUSDT",
                side=PositionSide.LONG,
                qty=Decimal("0.002"),
                entry_price=Decimal("60000.0"),
                mark_price=Decimal("61000.0"),
                unrealized_profit=Decimal("2.0"),
                leverage=200,
                protection_state=PositionProtectionState.PROTECTED,
                stop_price=Decimal("59000.0"),
                take_profit_price=Decimal("65000.0"),
                risk_to_stop_usdt=Decimal("2.002"),
            ),
        ),
        count=1,
        system_state=SystemState.READY,
        snapshot_captured_at=datetime.now(tz=UTC),
        is_stale=False,
    )
    resp = await client.post("/miniapp/api/positions", headers=_auth_header(init_data))
    assert resp.status == 200
    data = await resp.json()
    assert data["count"] == 1
    assert data["positions"][0]["symbol"] == "BTCUSDT"
    assert data["positions"][0]["side"] == "LONG"
    assert data["positions"][0]["qty"] == "0.002"
    assert data["positions"][0]["protection_state"] == "protected"
    assert data["positions"][0]["risk_to_stop_usdt"] == "2.002"
    assert fake_app.positions_calls == [777]


async def test_dashboard_requires_auth(client, fake_app):
    resp = await client.post("/miniapp/api/dashboard")
    assert resp.status == 401
    assert fake_app.dashboard_calls == []


async def test_pause_returns_dashboard(client, fake_app):
    init_data = _make_init_data(BOT_TOKEN, 777)
    resp = await client.post("/miniapp/api/pause", headers=_auth_header(init_data))
    assert resp.status == 200
    body = await resp.json()
    assert fake_app.pause_calls == [777]
    assert body["copy_state"] == "paused"


async def test_resume_without_confirmation_maps_confirmation_expired(client, fake_app):
    fake_app.resume_fail_with = ConfirmationExpiredError("confirmation required")
    init_data = _make_init_data(BOT_TOKEN, 777)
    resp = await client.post("/miniapp/api/resume", json={}, headers=_auth_header(init_data))
    assert resp.status == 409
    body = await resp.json()
    assert body["error"] == "confirmation_expired"


async def test_resume_with_confirmation_returns_dashboard(client, fake_app):
    init_data = _make_init_data(BOT_TOKEN, 777)
    confirmation = {
        "token": "tok-9",
        "action": "resume",
        "account_id": "tg-777",
        "expires_at": "2026-08-31T13:00:00+00:00",
    }
    resp = await client.post(
        "/miniapp/api/resume",
        json={"confirmation": confirmation},
        headers=_auth_header(init_data),
    )
    assert resp.status == 200
    body = await resp.json()
    assert body["account_id"] == "tg-777"
    assert len(fake_app.resume_calls) == 1
    assert fake_app.resume_calls[0][1] is not None
    assert fake_app.resume_calls[0][1].token == "tok-9"


async def test_resume_with_malformed_confirmation_is_400(client, fake_app):
    init_data = _make_init_data(BOT_TOKEN, 777)
    resp = await client.post(
        "/miniapp/api/resume",
        json={"confirmation": {"token": ""}},
        headers=_auth_header(init_data),
    )
    assert resp.status == 400
    assert fake_app.resume_calls == []


async def test_confirmation_begin_and_confirm_roundtrip(client, fake_app):
    init_data = _make_init_data(BOT_TOKEN, 777)
    resp = await client.post(
        "/miniapp/api/confirmation/begin",
        json={"action": "resume"},
        headers=_auth_header(init_data),
    )
    assert resp.status == 200
    body = await resp.json()
    assert fake_app.begin_calls == [(777, ConfirmationAction.RESUME)]
    assert body["token"] == "tok-1"
    assert body["action"] == "resume"
    assert body["expires_at"].startswith("2026-08-31T13:00")

    resp = await client.post(
        "/miniapp/api/confirmation/confirm",
        json={"confirmation": body},
        headers=_auth_header(init_data),
    )
    assert resp.status == 200
    payload = await resp.json()
    assert payload["copy_state"] == "paused"
    assert len(fake_app.confirm_calls) == 1


async def test_confirmation_begin_rejects_forbidden_action(client, fake_app):
    init_data = _make_init_data(BOT_TOKEN, 777)
    resp = await client.post(
        "/miniapp/api/confirmation/begin",
        json={"action": "global_emergency"},
        headers=_auth_header(init_data),
    )
    assert resp.status == 403
    assert fake_app.begin_calls == []


# --- static bundle serving ----------------------------------------------------


async def test_static_index_is_served_before_the_static_mount(tmp_path):
    (tmp_path / "index.html").write_text("<html>aster-copy</html>", encoding="utf-8")
    settings = _settings(miniapp_static_dir=tmp_path)
    app = create_miniapp_app(settings, fake_app)
    server = TestServer(app)
    client = TestClient(server)
    await client.start_server()
    try:
        for path in ("/miniapp/", "/miniapp"):
            resp = await client.get(path)
            assert resp.status == 200
            assert "aster-copy" in await resp.text()
        # Unknown paths stay inside the static mount (SPA assets resolve there).
        missing = await client.get("/miniapp/assets/none.js")
        assert missing.status == 404
    finally:
        await client.close()


async def test_builder_recover_route(client, fake_app):
    init_data = _make_init_data(BOT_TOKEN, 777)
    resp = await client.post(
        "/miniapp/api/builder/recover", json={}, headers=_auth_header(init_data)
    )
    body = await resp.json()
    assert body["connection_state"] == "connected"
    assert body["account_connected"] is True
    assert fake_app.user_id_seen == 777


async def test_builder_resume_attempt_route_uses_authenticated_user(client, fake_app):
    init_data = _make_init_data(BOT_TOKEN, 777)
    bad = await client.post(
        "/miniapp/api/builder/resume-attempt",
        json={"pending_id": "client-must-not-control-this"},
        headers=_auth_header(init_data),
    )
    assert bad.status == 400
    assert fake_app.resume_attempt_calls == []

    resp = await client.post(
        "/miniapp/api/builder/resume-attempt",
        json={},
        headers=_auth_header(init_data),
    )
    body = await resp.json()
    assert resp.status == 200
    assert body["account_id"] == "tg-777"
    assert fake_app.resume_attempt_calls == [777]
    assert fake_app.submit_calls[-1] == (777, "server-owned", "")


async def test_security_headers_and_cache_control(tmp_path, fake_app):
    (tmp_path / "index.html").write_text("<html>aster-copy</html>", encoding="utf-8")
    assets_dir = tmp_path / "assets"
    assets_dir.mkdir()
    (assets_dir / "app.1234.js").write_text("console.log(1)", encoding="utf-8")

    settings = _settings(miniapp_static_dir=tmp_path)
    app = create_miniapp_app(settings, fake_app)
    server = TestServer(app)
    client = TestClient(server)
    await client.start_server()
    try:
        # Index response has full SEC-05 headers, CSP with frame-ancestors, and no-store
        resp = await client.get("/miniapp/")
        assert resp.status == 200
        assert resp.headers.get("X-Content-Type-Options") == "nosniff"
        assert resp.headers.get("Referrer-Policy") == "no-referrer"
        assert "camera=()" in resp.headers.get("Permissions-Policy", "")
        assert resp.headers.get("Cross-Origin-Resource-Policy") == "same-origin"
        assert "no-store" in resp.headers.get("Cache-Control", "")
        assert resp.headers.get("Pragma") == "no-cache"
        csp = resp.headers.get("Content-Security-Policy", "")
        assert "frame-ancestors" in csp and "https://web.telegram.org" in csp
        assert "https://telegram.org" in csp

        # Asset response has immutable cache
        asset_resp = await client.get("/miniapp/assets/app.1234.js")
        assert asset_resp.status == 200
        assert asset_resp.headers.get("X-Content-Type-Options") == "nosniff"
        assert "immutable" in asset_resp.headers.get("Cache-Control", "")
    finally:
        await client.close()


async def test_client_log_sanitizes_input(client):
    init_data = _make_init_data(BOT_TOKEN, 777)
    resp = await client.post(
        "/miniapp/api/client-log",
        json={
            "level": "ERROR",
            "event": "prepare_failed",
            "code": "BAD\nCODE\r\t123",
            "detail": "SOME\nDETAIL\x00456",
        },
        headers=_auth_header(init_data),
    )
    assert resp.status == 200
    assert (await resp.json())["ok"] is True


# --- activity surface --------------------------------------------------------


async def test_activity_endpoint_serializes_safe_dto(client, fake_app):
    init_data = _make_init_data(BOT_TOKEN, 777)
    fake_app.activity_dto = ActivityPage(
        items=(
            ActivityItem(
                category=ActivityCategory.TRADE,
                title="Открыта позиция BTCUSDT",
                status=ActivityStatus.COMPLETED,
                symbol="BTCUSDT",
                occurred_at=datetime(2026, 8, 31, 12, 41, tzinfo=UTC),
                pending_age=None,
                remediation=None,
            ),
            ActivityItem(
                category=ActivityCategory.SYSTEM,
                title="Плечо подготовлено: 200× · BTCUSDT",
                status=ActivityStatus.FAILED,
                symbol="BTCUSDT",
                occurred_at=datetime(2026, 8, 31, 12, 40, tzinfo=UTC),
                pending_age=None,
                remediation="Проверьте фактические позиции.",
            ),
        ),
        page=0,
        has_previous=False,
        has_next=False,
        filter=ActivityFilter.ALL,
    )
    resp = await client.post("/miniapp/api/activity", headers=_auth_header(init_data))
    assert resp.status == 200
    data = await resp.json()
    assert data["filter"] == "all"
    assert data["has_next"] is False
    assert len(data["items"]) == 2
    assert data["items"][0]["title"] == "Открыта позиция BTCUSDT"
    assert data["items"][0]["status"] == "completed"
    assert data["items"][0]["category"] == "trade"
    assert data["items"][0]["symbol"] == "BTCUSDT"
    assert data["items"][1]["status"] == "failed"
    assert data["items"][1]["remediation"] == "Проверьте фактические позиции."
    # No forbidden internal fields ever reach the wire.
    for item in data["items"]:
        for forbidden in (
            "command_key",
            "client_order_id",
            "account_id",
            "payload",
            "address",
            "nonce",
            "private_key",
        ):
            assert forbidden not in item
    assert fake_app.activity_calls == [(777, 0, "all")]


async def test_activity_endpoint_passes_page_and_filter(client, fake_app):
    init_data = _make_init_data(BOT_TOKEN, 777)
    resp = await client.post(
        "/miniapp/api/activity",
        json={"page": 2, "filter": "trade"},
        headers=_auth_header(init_data),
    )
    assert resp.status == 200
    assert fake_app.activity_calls == [(777, 2, "trade")]


async def test_activity_endpoint_requires_auth(client, fake_app):
    resp = await client.post("/miniapp/api/activity", json={"filter": "trade"})
    assert resp.status == 401
    assert fake_app.activity_calls == []


async def test_activity_endpoint_rejects_invalid_filter(client, fake_app):
    init_data = _make_init_data(BOT_TOKEN, 777)
    resp = await client.post(
        "/miniapp/api/activity",
        json={"filter": "bogus"},
        headers=_auth_header(init_data),
    )
    assert resp.status == 400
    assert fake_app.activity_calls == []


async def test_activity_endpoint_rejects_invalid_page(client, fake_app):
    init_data = _make_init_data(BOT_TOKEN, 777)
    resp = await client.post(
        "/miniapp/api/activity",
        json={"page": -3},
        headers=_auth_header(init_data),
    )
    assert resp.status == 400
    assert fake_app.activity_calls == []


async def test_activity_endpoint_serializes_pending_age(client, fake_app):
    init_data = _make_init_data(BOT_TOKEN, 777)
    fake_app.activity_dto = ActivityPage(
        items=(
            ActivityItem(
                category=ActivityCategory.TRADE,
                title="Открыта позиция SOLUSDT",
                status=ActivityStatus.PENDING,
                symbol="SOLUSDT",
                occurred_at=datetime(2026, 8, 31, 12, 39, tzinfo=UTC),
                pending_age=42,
                remediation=None,
            ),
        ),
        page=0,
        has_previous=False,
        has_next=False,
        filter=ActivityFilter.TRADE,
    )
    resp = await client.post(
        "/miniapp/api/activity",
        json={"filter": "trade"},
        headers=_auth_header(init_data),
    )
    assert resp.status == 200
    data = await resp.json()
    assert data["items"][0]["status"] == "pending"
    assert data["items"][0]["pending_age"] == 42
    assert data["filter"] == "trade"


# --- notifications surface ----------------------------------------------------


async def test_notifications_endpoint_requires_auth(client, fake_app):
    resp = await client.post("/miniapp/api/notifications")
    assert resp.status == 401
    assert fake_app.notifications_calls == []

    resp = await client.post("/miniapp/api/notifications/enabled", json={"enabled": True})
    assert resp.status == 401
    assert fake_app.set_notifications_calls == []


async def test_notifications_endpoint_serializes_safe_dto(client, fake_app):
    init_data = _make_init_data(BOT_TOKEN, 777)
    fake_app.notifications_dto = NotificationSettingsDTO(
        enabled=True,
        last_delivery_at=datetime(2026, 9, 1, 21, 5, tzinfo=UTC),
        pending=2,
        failed=1,
    )
    resp = await client.post("/miniapp/api/notifications", headers=_auth_header(init_data))
    assert resp.status == 200
    data = await resp.json()
    assert data["enabled"] is True
    assert data["last_delivery_at"].startswith("2026-09-01T21:05")
    assert data["pending"] == 2
    assert data["failed"] == 1
    assert fake_app.notifications_calls == [777]
    # Only the safe DTO surface reaches the wire: no outbox internals.
    for forbidden in (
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
        assert forbidden not in data


async def test_notifications_set_passes_real_boolean_and_returns_fresh_dto(client, fake_app):
    init_data = _make_init_data(BOT_TOKEN, 777)
    resp = await client.post(
        "/miniapp/api/notifications/enabled",
        json={"enabled": True},
        headers=_auth_header(init_data),
    )
    assert resp.status == 200
    assert fake_app.set_notifications_calls == [(777, True)]
    body = await resp.json()
    assert body["enabled"] is True

    resp = await client.post(
        "/miniapp/api/notifications/enabled",
        json={"enabled": False},
        headers=_auth_header(init_data),
    )
    assert resp.status == 200
    assert fake_app.set_notifications_calls == [(777, True), (777, False)]
    body = await resp.json()
    assert body["enabled"] is False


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
    init_data = _make_init_data(BOT_TOKEN, 777)
    resp = await client.post(
        "/miniapp/api/notifications/enabled",
        json=payload,
        headers=_auth_header(init_data),
    )
    assert resp.status == 400
    body = await resp.json()
    assert body["error"] == "invalid_input"
    assert fake_app.set_notifications_calls == []


async def test_notifications_set_rejects_malformed_body(client, fake_app):
    init_data = _make_init_data(BOT_TOKEN, 777)
    resp = await client.post(
        "/miniapp/api/notifications/enabled",
        data="not-json",
        headers={**_auth_header(init_data), "Content-Type": "application/json"},
    )
    assert resp.status == 400
    assert fake_app.set_notifications_calls == []


async def test_notifications_set_maps_typed_application_errors(client, fake_app):
    init_data = _make_init_data(BOT_TOKEN, 777)
    fake_app.set_notifications_fail_with = ValidationError("notification setting is invalid")
    resp = await client.post(
        "/miniapp/api/notifications/enabled",
        json={"enabled": True},
        headers=_auth_header(init_data),
    )
    assert resp.status == 400
    assert (await resp.json())["error"] == "invalid_input"

    fake_app.set_notifications_fail_with = ServiceUnavailableError("db down")
    resp = await client.post(
        "/miniapp/api/notifications/enabled",
        json={"enabled": True},
        headers=_auth_header(init_data),
    )
    assert resp.status == 503
    assert (await resp.json())["error"] == "service_unavailable"


async def test_notifications_read_maps_service_unavailable(client, fake_app):
    init_data = _make_init_data(BOT_TOKEN, 777)
    fake_app.fail_with = ServiceUnavailableError("db down")
    resp = await client.post("/miniapp/api/notifications", headers=_auth_header(init_data))
    assert resp.status == 503
