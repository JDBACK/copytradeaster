"""Regression tests for Mini App HTTP/WS security (SEC-01..16), Seam B/D, S6, and live fallback."""

from __future__ import annotations

import asyncio
import hashlib
import hmac
import json
import logging
import time
from dataclasses import dataclass, field
from decimal import Decimal
from types import SimpleNamespace
from typing import Any
from urllib.parse import urlencode

import pytest
from aiohttp import WSCloseCode, WSMsgType
from aiohttp.test_utils import TestClient, TestServer, make_mocked_request

from copytradeaster.application.models import (
    Confirmation,
    ConfirmationAction,
    DashboardDTO,
    PositionPageDTO,
    UserContext,
    UserRole,
)
from copytradeaster.config import Settings
from copytradeaster.miniapp.live import (
    LiveGrant,
    LiveTicketRateLimitError,
    LiveTicketStore,
    MiniAppLiveHub,
    MiniAppLiveRuntime,
)
from copytradeaster.miniapp.server import APP_KEEPALIVE_TIMEOUT_S, create_miniapp_app
from copytradeaster.miniapp.transport import (
    RateLimitConfig,
    client_ip,
    host_matches_allowlist,
    is_loopback_host,
    resolve_identity,
)
from copytradeaster.miniapp.ws import build_ws_handlers

BOT_TOKEN = "123456:TEST-TOKEN"


def _make_init_data(
    token: str,
    user_id: int,
    *,
    is_bot: bool = False,
    auth_date: int | None = None,
    extra_pairs: list[tuple[str, str]] | None = None,
) -> str:
    user_json = json.dumps(
        {"id": user_id, "first_name": "T", "is_bot": is_bot}, separators=(",", ":")
    )
    pairs = {
        "auth_date": str(auth_date if auth_date is not None else int(time.time())),
        "query_id": "AAF" + "0" * 10,
        "user": user_json,
    }
    data_check_string = "\n".join(f"{k}={v}" for k, v in sorted(pairs.items()))
    secret_key = hmac.new(b"WebAppData", token.encode(), hashlib.sha256).digest()
    signature = hmac.new(secret_key, data_check_string.encode(), hashlib.sha256).hexdigest()
    items = [*pairs.items(), ("hash", signature)]
    if extra_pairs:
        items.extend(extra_pairs)
    return urlencode(items)


def _auth(user_id: int = 777) -> dict[str, str]:
    return {"X-Telegram-Init-Data": _make_init_data(BOT_TOKEN, user_id)}


def _settings(**overrides: Any) -> Settings:
    return Settings(
        _env_file=None,
        encryption_key="00" * 32,
        telegram_bot_token=BOT_TOKEN,
        miniapp_enabled=True,
        **overrides,
    )


@dataclass
class _AppDouble:
    allowed: bool = True
    dashboard_calls: list[tuple[int, bool]] = field(default_factory=list)
    positions_calls: list[tuple[int, bool]] = field(default_factory=list)
    begin_calls: list[tuple[int, ConfirmationAction]] = field(default_factory=list)
    confirm_calls: list[tuple[int, Confirmation]] = field(default_factory=list)
    resume_calls: list[tuple[int, Confirmation | None]] = field(default_factory=list)

    async def authorize(self, user_id: int, chat_id: int, chat_type: str) -> UserContext:
        return UserContext(
            user_id=user_id,
            chat_id=chat_id,
            role=UserRole.USER,
            allowed=self.allowed,
        )

    async def dashboard(self, user_id: int, refresh: bool = False) -> DashboardDTO:
        self.dashboard_calls.append((user_id, refresh))
        return DashboardDTO(account_id="acct-1")

    async def positions(self, user_id: int, refresh: bool = False) -> PositionPageDTO:
        self.positions_calls.append((user_id, refresh))
        return PositionPageDTO()

    async def begin_confirmation(
        self, user_id: int, action: ConfirmationAction, account_id: str | None = None
    ) -> Confirmation:
        self.begin_calls.append((user_id, action))
        return Confirmation(token="tok-1", action=action, account_id=account_id)

    async def confirm_action(self, user_id: int, confirmation: Confirmation) -> DashboardDTO:
        self.confirm_calls.append((user_id, confirmation))
        return DashboardDTO(account_id="acct-1")

    async def resume(self, user_id: int, confirmation: Confirmation | None = None) -> DashboardDTO:
        self.resume_calls.append((user_id, confirmation))
        return DashboardDTO(account_id="acct-1")


class _StubLive:
    def __init__(
        self,
        *,
        max_per_user: int = 4,
        max_global: int = 64,
        max_pre_auth: int = 16,
        max_tickets_per_user: int = 8,
    ) -> None:
        self.hub = MiniAppLiveHub(
            max_per_user=max_per_user,
            max_global=max_global,
            max_pre_auth=max_pre_auth,
        )
        self.tickets = LiveTicketStore(max_per_user=max_tickets_per_user)
        self.access_enabled = True
        self.issue_error: Exception | None = None

    async def issue_ticket(self, user_id: int) -> dict[str, Any] | None:
        if self.issue_error is not None:
            raise self.issue_error
        if not self.access_enabled:
            return None
        token = await self.tickets.issue(LiveGrant(user_id, f"acct-{user_id}"))
        return {"ticket": token, "expires_in": int(self.tickets.ttl_s)}

    async def consume_ticket(self, token: str) -> LiveGrant | None:
        grant = await self.tickets.consume(token)
        if grant is None or not self.access_enabled:
            return None
        return grant

    async def evict_user(self, user_id: int, close_code: int = 4003) -> int:
        await self.tickets.purge_user(user_id)
        return await self.hub.evict_user(user_id, close_code=close_code)

    async def evict_account(self, account_id: str, close_code: int = 4003) -> int:
        await self.tickets.purge_account(account_id)
        return await self.hub.evict_account(account_id, close_code=close_code)


async def _start_client(
    settings: Settings,
    app_double: _AppDouble,
    live: Any = None,
    *,
    rate_limits: RateLimitConfig | None = None,
) -> TestClient:
    web_app = create_miniapp_app(settings, app_double, live, rate_limits=rate_limits)  # type: ignore[arg-type]
    client = TestClient(TestServer(web_app))
    await client.start_server()
    return client


# --- SEC-01: no traceback/URL leak on live ticket failure --------------------


async def test_sec01_live_ticket_failure_logs_only_exception_class(caplog) -> None:
    live = _StubLive()
    live.issue_error = RuntimeError("https://secret-upstream.example?signature=deadbeef")
    client = await _start_client(_settings(), _AppDouble(), live)
    try:
        with caplog.at_level(logging.WARNING):
            resp = await client.post("/miniapp/api/live-ticket", json={}, headers=_auth(777))
        assert resp.status == 503
        rendered = "\n".join(rec.getMessage() for rec in caplog.records)
        assert "RuntimeError" in rendered
        assert "deadbeef" not in rendered
        assert "secret-upstream" not in rendered
        assert all(rec.exc_info is None for rec in caplog.records)
    finally:
        await client.close()


# --- SEC-04: dev unsigned header lockdown ------------------------------------


@pytest.mark.parametrize(
    "header_name,header_val",
    [
        ("X-Forwarded-For", "1.2.3.4"),
        ("CF-Connecting-IP", "1.2.3.4"),
        ("Forwarded", "for=1.2.3.4"),
        ("X-Real-IP", "1.2.3.4"),
        ("CF-Ray", "abc123"),
    ],
)
async def test_sec04_dev_unsigned_rejects_any_proxy_header(header_name, header_val) -> None:
    cfg = _settings(miniapp_dev_unsigned=True, miniapp_dev_user_id=777)
    client = await _start_client(cfg, _AppDouble())
    try:
        resp = await client.post(
            "/miniapp/api/dashboard",
            json={},
            headers={"X-Dev-User-Id": "777", header_name: header_val},
        )
        assert resp.status == 401
    finally:
        await client.close()


async def test_sec04_dev_unsigned_rejects_public_url_and_non_loopback_bind() -> None:
    cfg_pub = _settings(miniapp_public_url="https://app.example.com").model_copy(
        update={"miniapp_dev_unsigned": True, "miniapp_dev_user_id": 777}
    )
    client = await _start_client(cfg_pub, _AppDouble())
    try:
        resp = await client.post(
            "/miniapp/api/dashboard", json={}, headers={"X-Dev-User-Id": "777"}
        )
        assert resp.status == 401
    finally:
        await client.close()

    cfg_bind = _settings().model_copy(
        update={
            "miniapp_bind_host": "0.0.0.0",
            "miniapp_dev_unsigned": True,
            "miniapp_dev_user_id": 777,
        }
    )
    client2 = await _start_client(cfg_bind, _AppDouble())
    try:
        resp = await client2.post(
            "/miniapp/api/dashboard", json={}, headers={"X-Dev-User-Id": "777"}
        )
        assert resp.status == 401
    finally:
        await client2.close()


# --- SEC-05 & SEC-15: headers on HTTPException, HSTS, dotfiles, Host, IP -----


async def test_sec05_and_sec15_headers_on_errors_redirects_hsts_dotfiles_and_host(tmp_path) -> None:
    (tmp_path / "index.html").write_text("<html>ok</html>", encoding="utf-8")
    (tmp_path / ".env").write_text("SECRET=1", encoding="utf-8")
    vite_dir = tmp_path / ".vite"
    vite_dir.mkdir()
    (vite_dir / "manifest.json").write_text("{}", encoding="utf-8")

    cfg = _settings(miniapp_static_dir=tmp_path, miniapp_public_url="https://mini.example.com")
    client = await _start_client(cfg, _AppDouble())
    try:
        # 302 redirect (web.HTTPFound) receives full security headers + HSTS
        redir = await client.get("/", allow_redirects=False)
        assert redir.status == 302
        assert redir.headers["X-Content-Type-Options"] == "nosniff"
        assert redir.headers["Referrer-Policy"] == "no-referrer"
        assert "camera=()" in redir.headers["Permissions-Policy"]
        assert redir.headers["Cross-Origin-Resource-Policy"] == "same-origin"
        assert "max-age=31536000" in redir.headers["Strict-Transport-Security"]

        # 404 on missing asset receives security headers and no-store (never immutable)
        missing = await client.get("/miniapp/assets/missing.js")
        assert missing.status == 404
        assert missing.headers["X-Content-Type-Options"] == "nosniff"
        assert "no-store" in missing.headers["Cache-Control"]

        # 405 method not allowed receives security headers
        bad_method = await client.delete("/miniapp/api/dashboard")
        assert bad_method.status == 405
        assert bad_method.headers["X-Content-Type-Options"] == "nosniff"
        assert "no-store" in bad_method.headers["Cache-Control"]
        assert bad_method.headers["Pragma"] == "no-cache"

        # API JSON responses emit Cache-Control: no-store
        api_resp = await client.post("/miniapp/api/dashboard", json={}, headers=_auth())
        assert api_resp.status == 200
        assert api_resp.headers["Cache-Control"] == "no-store, max-age=0"
        assert api_resp.headers["Pragma"] == "no-cache"

        # SEC-15: dotfiles always 404 (even if present in static_dir)
        for dot_path in (
            "/.env",
            "/miniapp/.env",
            "/miniapp/.vite/manifest.json",
            "/miniapp/%2eenv",
        ):
            dot_resp = await client.get(dot_path)
            assert dot_resp.status == 404, dot_path
            assert dot_resp.headers["X-Content-Type-Options"] == "nosniff"

        # SEC-15: unknown or malformed Host:port rejected 400
        for bad_host_val in (
            "evil.attacker.invalid",
            "127.0.0.1:evil.com",
            "[::1]evil.com",
            "[::1]:abc",
            "127.0.0.1:99999",
            "127.0.0.1:0",
            "127.0.0.1:",
            "mini.example.com:8443",
        ):
            assert not is_loopback_host(bad_host_val), bad_host_val
            assert not host_matches_allowlist(bad_host_val, cfg), bad_host_val
            bad_host = await client.post(
                "/miniapp/api/dashboard",
                json={},
                headers={**_auth(), "Host": bad_host_val},
            )
            assert bad_host.status == 400, bad_host_val
            assert (await bad_host.json())["error"] == "invalid_host"
            assert bad_host.headers["X-Content-Type-Options"] == "nosniff"

        for good_loopback in (
            "127.0.0.1",
            "127.0.0.1:8080",
            "localhost:5173",
            "[::1]",
            "[::1]:8080",
        ):
            assert is_loopback_host(good_loopback), good_loopback
            assert host_matches_allowlist(good_loopback, cfg), good_loopback

        # Configured public host accepted (with or without standard TLS port)
        for good_pub in ("mini.example.com", "mini.example.com:443"):
            pub_host = await client.post(
                "/miniapp/api/dashboard",
                json={},
                headers={**_auth(), "Host": good_pub},
            )
            assert pub_host.status == 200, good_pub
    finally:
        await client.close()

    assert APP_KEEPALIVE_TIMEOUT_S == 15.0


def test_sec15_client_ip_trusts_proxy_headers_only_from_loopback_with_public_url() -> None:
    pub_cfg = _settings(miniapp_public_url="https://mini.example.com")
    local_cfg = _settings(miniapp_public_url="")

    req_loopback_cf = SimpleNamespace(
        remote="127.0.0.1",
        headers={"CF-Connecting-IP": "203.0.113.10", "X-Forwarded-For": "198.51.100.1"},
    )
    assert client_ip(req_loopback_cf, pub_cfg) == "203.0.113.10"  # type: ignore[arg-type]
    assert client_ip(req_loopback_cf, local_cfg) == "127.0.0.1"  # type: ignore[arg-type]

    req_non_loopback = SimpleNamespace(
        remote="192.0.2.50",
        headers={"CF-Connecting-IP": "203.0.113.10"},
    )
    assert client_ip(req_non_loopback, pub_cfg) == "192.0.2.50"  # type: ignore[arg-type]


# --- SEC-06 & Seam D & Seam B: first-frame WS auth, Origin, caps, eviction ---


async def test_sec06_ws_first_frame_auth_rejects_query_ticket_and_post_auth_frames() -> None:
    live = _StubLive()
    client = await _start_client(_settings(), _AppDouble(), live)
    try:
        resp = await client.post("/miniapp/api/live-ticket", json={}, headers=_auth(777))
        assert resp.status == 200
        ticket = (await resp.json())["ticket"]

        # ?ticket= query auth is rejected with 400
        bad_query = await client.get(f"/miniapp/api/live?ticket={ticket}")
        assert bad_query.status == 400
        assert (await bad_query.json())["error"] == "invalid_auth_transport"

        # First-frame auth succeeds and receives hello
        ws = await client.ws_connect("/miniapp/api/live")
        await ws.send_json({"type": "auth", "ticket": ticket})
        hello = await ws.receive_json(timeout=2.0)
        assert hello["type"] == "hello"
        assert hello["revision"] == 0

        # Live invalidation arrives after auth
        live.hub.publish_history("acct-777")
        update = await ws.receive_json(timeout=2.0)
        assert update["type"] == "update"
        assert update["resources"] == ["history"]

        # Any post-auth client frame triggers RFC 6455 1008 POLICY_VIOLATION
        await ws.send_str("unexpected-client-frame")
        close_msg = await ws.receive(timeout=2.0)
        assert close_msg.type in {WSMsgType.CLOSE, WSMsgType.CLOSED}
        assert ws.close_code == WSCloseCode.POLICY_VIOLATION
    finally:
        await client.close()


async def test_sec06_ws_invalid_ticket_and_timeout_close_with_4001() -> None:
    live = _StubLive()
    cfg = _settings()
    ws_handlers = build_ws_handlers(cfg, live, auth_timeout_s=0.1)  # type: ignore[arg-type]
    from aiohttp import web

    app = web.Application()
    app.router.add_get("/miniapp/api/live", ws_handlers["live_socket"])
    client = TestClient(TestServer(app))
    await client.start_server()
    try:
        # Bad ticket closes 4001
        ws_bad = await client.ws_connect("/miniapp/api/live")
        await ws_bad.send_json({"type": "auth", "ticket": "bogus-ticket"})
        msg = await ws_bad.receive(timeout=2.0)
        assert msg.type in {WSMsgType.CLOSE, WSMsgType.CLOSED}
        assert ws_bad.close_code == 4001

        # Silent pre-auth client times out with 4001
        ws_timeout = await client.ws_connect("/miniapp/api/live")
        msg2 = await ws_timeout.receive(timeout=2.0)
        assert msg2.type in {WSMsgType.CLOSE, WSMsgType.CLOSED}
        assert ws_timeout.close_code == 4001
    finally:
        await client.close()


async def test_sec06_ws_origin_validation_and_per_user_and_ticket_caps() -> None:
    live = _StubLive(max_per_user=2, max_global=4, max_tickets_per_user=2)
    cfg = _settings(miniapp_public_url="https://mini.example.com")
    client = await _start_client(cfg, _AppDouble(), live)
    try:
        # Mismatched Origin -> 403
        bad_origin = await client.get(
            "/miniapp/api/live", headers={"Origin": "https://evil.example.com"}
        )
        assert bad_origin.status == 403
        assert (await bad_origin.json())["error"] == "invalid_origin"

        # Absent Origin with proxy header or Sec-Fetch-* -> 403
        proxied_no_origin = await client.get(
            "/miniapp/api/live", headers={"CF-Connecting-IP": "203.0.113.5"}
        )
        assert proxied_no_origin.status == 403
        browser_no_origin = await client.get(
            "/miniapp/api/live", headers={"Sec-Fetch-Mode": "websocket"}
        )
        assert browser_no_origin.status == 403

        # Per-user pending ticket cap (2) returns 429 without evicting another user's ticket
        t1 = (
            await (await client.post("/miniapp/api/live-ticket", json={}, headers=_auth(10))).json()
        )["ticket"]
        _t2 = (
            await (await client.post("/miniapp/api/live-ticket", json={}, headers=_auth(10))).json()
        )["ticket"]
        overflow = await client.post("/miniapp/api/live-ticket", json={}, headers=_auth(10))
        assert overflow.status == 429
        assert (await overflow.json())["error"] == "too_many_tickets"

        # Another user's ticket still issues cleanly and first user's ticket wasn't evicted
        other_resp = await client.post("/miniapp/api/live-ticket", json={}, headers=_auth(20))
        assert other_resp.status == 200
        other_ticket = (await other_resp.json())["ticket"]
        assert await live.tickets.consume(other_ticket) == LiveGrant(20, "acct-20")

        # Allowed public Origin connects cleanly; 3rd socket for user 10 evicts oldest with 4009
        ws1 = await client.ws_connect(
            "/miniapp/api/live", headers={"Origin": "https://mini.example.com"}
        )
        await ws1.send_json({"type": "auth", "ticket": t1})
        assert (await ws1.receive_json(timeout=2.0))["type"] == "hello"

        ws2 = await client.ws_connect(
            "/miniapp/api/live", headers={"Origin": "https://mini.example.com"}
        )
        await ws2.send_json({"type": "auth", "ticket": _t2})
        assert (await ws2.receive_json(timeout=2.0))["type"] == "hello"

        t3 = (
            await (await client.post("/miniapp/api/live-ticket", json={}, headers=_auth(10))).json()
        )["ticket"]
        ws3 = await client.ws_connect(
            "/miniapp/api/live", headers={"Origin": "https://mini.example.com"}
        )
        await ws3.send_json({"type": "auth", "ticket": t3})
        assert (await ws3.receive_json(timeout=2.0))["type"] == "hello"

        evicted = await ws1.receive(timeout=2.0)
        assert evicted.type in {WSMsgType.CLOSE, WSMsgType.CLOSED}
        assert ws1.close_code == 4009

        # SEC-02 Seam B: evict_user closes remaining sockets with 4003 and purges pending tickets
        t4 = (
            await (await client.post("/miniapp/api/live-ticket", json={}, headers=_auth(10))).json()
        )["ticket"]
        evicted_count = await live.evict_user(10, close_code=4003)
        assert evicted_count == 2
        m2 = await ws2.receive(timeout=2.0)
        m3 = await ws3.receive(timeout=2.0)
        assert m2.type in {WSMsgType.CLOSE, WSMsgType.CLOSED} and ws2.close_code == 4003
        assert m3.type in {WSMsgType.CLOSE, WSMsgType.CLOSED} and ws3.close_code == 4003
        assert await live.tickets.consume(t4) is None
    finally:
        await client.close()


async def test_sec06_ticket_store_global_cap_never_evicts_other_users() -> None:
    store = LiveTicketStore(max_pending=2, max_per_user=2)
    victim = await store.issue(LiveGrant(1, "acct-1"))
    await store.issue(LiveGrant(2, "acct-2"))
    with pytest.raises(LiveTicketRateLimitError):
        await store.issue(LiveGrant(3, "acct-3"))
    assert await store.consume(victim) == LiveGrant(1, "acct-1")


# --- SEC-07, SEC-11, SEC-16: client-log auth, rate limits, strict JSON, confirmations ---


async def test_sec07_client_log_requires_authorization_logs_info_and_accepts_new_events(
    caplog,
) -> None:
    app_double = _AppDouble(allowed=False)
    client = await _start_client(_settings(), app_double)
    try:
        denied = await client.post(
            "/miniapp/api/client-log",
            json={"level": "error", "event": "reauthorize_prepare_failed", "code": "x"},
            headers=_auth(777),
        )
        assert denied.status == 403

        app_double.allowed = True
        with caplog.at_level(logging.INFO):
            for evt in (
                "reauthorize_prepare_failed",
                "reauthorize_submit_failed",
                "attempt_recovery_failed",
            ):
                ok = await client.post(
                    "/miniapp/api/client-log",
                    json={"level": "error", "event": evt, "code": "err_1", "detail": "ok"},
                    headers=_auth(777),
                )
                assert ok.status == 200
        info_logs = [
            rec
            for rec in caplog.records
            if rec.levelno == logging.INFO and "client_event" in rec.getMessage()
        ]
        warn_logs = [
            rec
            for rec in caplog.records
            if rec.levelno >= logging.WARNING and "client_event" in rec.getMessage()
        ]
        assert len(info_logs) == 3
        assert warn_logs == []
        joined = "\n".join(rec.getMessage() for rec in info_logs)
        assert "event=reauthorize_prepare_failed" in joined
        assert "event=reauthorize_submit_failed" in joined
        assert "event=attempt_recovery_failed" in joined
    finally:
        await client.close()


async def test_sec07_tiered_rate_limits_and_refresh_cooldown() -> None:
    now = [100.0]
    cfg = RateLimitConfig(
        unauth_per_min=6.0,
        unauth_burst=2,
        read_per_min=6.0,
        read_burst=5,
        mutation_per_min=6.0,
        mutation_burst=4,
        client_log_per_min=6.0,
        client_log_burst=2,
        refresh_cooldown_s=5.0,
        clock=lambda: now[0],
    )
    client = await _start_client(_settings(), _AppDouble(), rate_limits=cfg)
    try:
        # Unauth IP burst=2 -> 3rd gets 429
        assert (await client.post("/miniapp/api/dashboard")).status == 401
        assert (await client.post("/miniapp/api/dashboard")).status == 401
        rl_unauth = await client.post("/miniapp/api/dashboard")
        assert rl_unauth.status == 429
        assert "Retry-After" in rl_unauth.headers

        # Concurrent pullRefresh (dashboard + positions) both succeed;
        # immediate repeat hits 5s per-(user, path) cooldown.
        r_dash = await client.post(
            "/miniapp/api/dashboard", json={"refresh": True}, headers=_auth(777)
        )
        assert r_dash.status == 200
        r_pos = await client.post(
            "/miniapp/api/positions", json={"refresh": True}, headers=_auth(777)
        )
        assert r_pos.status == 200
        repeat_dash = await client.post(
            "/miniapp/api/dashboard", json={"refresh": True}, headers=_auth(777)
        )
        assert repeat_dash.status == 429

        # After 5s cooldown elapses, dashboard refresh succeeds again
        now[0] += 5.1
        r_after = await client.post(
            "/miniapp/api/dashboard", json={"refresh": True}, headers=_auth(777)
        )
        assert r_after.status == 200

        # Exhausting authenticated read burst (5) returns 429
        for _ in range(5):
            assert (
                await client.post("/miniapp/api/dashboard", json={}, headers=_auth(778))
            ).status == 200
        rl_read = await client.post("/miniapp/api/dashboard", json={}, headers=_auth(778))
        assert rl_read.status == 429
    finally:
        await client.close()


async def test_sec11_strict_init_data_and_follower_only_confirmations() -> None:
    app_double = _AppDouble()
    client = await _start_client(
        _settings(),
        app_double,
        rate_limits=RateLimitConfig(mutation_burst=30),
    )
    try:
        # Duplicate key in initData -> 401
        dup = _make_init_data(BOT_TOKEN, 777, extra_pairs=[("auth_date", "1")])
        r_dup = await client.post(
            "/miniapp/api/dashboard", json={}, headers={"X-Telegram-Init-Data": dup}
        )
        assert r_dup.status == 401

        # Bot user -> 401
        bot_init = _make_init_data(BOT_TOKEN, 777, is_bot=True)
        r_bot = await client.post(
            "/miniapp/api/dashboard", json={}, headers={"X-Telegram-Init-Data": bot_init}
        )
        assert r_bot.status == 401

        # Zero/negative user id -> 401
        neg_init = _make_init_data(BOT_TOKEN, 0)
        r_neg = await client.post(
            "/miniapp/api/dashboard", json={}, headers={"X-Telegram-Init-Data": neg_init}
        )
        assert r_neg.status == 401

        # Oversized initData (> 8192 bytes) rejected by resolver and over HTTP
        huge = _make_init_data(BOT_TOKEN, 777) + "&pad=" + ("a" * 9000)
        huge_req = make_mocked_request(
            "POST",
            "/miniapp/api/dashboard",
            headers={"X-Telegram-Init-Data": huge},
        )
        assert resolve_identity(huge_req, _settings()) is None
        r_huge = await client.post(
            "/miniapp/api/dashboard", json={}, headers={"X-Telegram-Init-Data": huge}
        )
        assert r_huge.status in {400, 401}

        # Confirmation endpoints forbid EMERGENCY & GLOBAL_* with 403 BEFORE reaching application
        for action in ("emergency", "global_pause", "global_resume", "global_emergency"):
            r_begin = await client.post(
                "/miniapp/api/confirmation/begin",
                json={"action": action},
                headers=_auth(777),
            )
            assert r_begin.status == 403
            r_confirm = await client.post(
                "/miniapp/api/confirmation/confirm",
                json={"confirmation": {"token": "tok-1", "action": action}},
                headers=_auth(777),
            )
            assert r_confirm.status == 403
        assert app_double.begin_calls == []
        assert app_double.confirm_calls == []

        # RESUME and DISCONNECT remain permitted
        for action in ("resume", "disconnect"):
            r_ok = await client.post(
                "/miniapp/api/confirmation/begin",
                json={"action": action},
                headers=_auth(777),
            )
            assert r_ok.status == 200

        # /miniapp/api/resume rejects forbidden actions (403) and wrong follower action (400)
        for forbidden_action in ("emergency", "global_pause", "global_resume", "global_emergency"):
            r_forb = await client.post(
                "/miniapp/api/resume",
                json={"confirmation": {"token": "tok-1", "action": forbidden_action}},
                headers=_auth(777),
            )
            assert r_forb.status == 403
        r_wrong = await client.post(
            "/miniapp/api/resume",
            json={"confirmation": {"token": "tok-1", "action": "disconnect"}},
            headers=_auth(777),
        )
        assert r_wrong.status == 400
        assert app_double.resume_calls == []

        r_resume_ok = await client.post(
            "/miniapp/api/resume",
            json={"confirmation": {"token": "tok-1", "action": "resume"}},
            headers=_auth(777),
        )
        assert r_resume_ok.status == 200
        assert len(app_double.resume_calls) == 1
    finally:
        await client.close()


async def test_sec16_drops_query_refresh_and_enforces_strict_json_bodies() -> None:
    app_double = _AppDouble()
    client = await _start_client(_settings(), app_double)
    try:
        # ?refresh=true query param is ignored
        r1 = await client.post("/miniapp/api/dashboard?refresh=true", headers=_auth(777))
        assert r1.status == 200
        r2 = await client.post("/miniapp/api/positions?refresh=1", headers=_auth(777))
        assert r2.status == 200
        assert app_double.dashboard_calls == [(777, False)]
        assert app_double.positions_calls == [(777, False)]

        # Unknown keys and non-string primitives rejected with 400
        for path, payload in (
            ("/miniapp/api/dashboard", {"refresh": True, "extra": 1}),
            ("/miniapp/api/positions", {"refresh": "true"}),
            ("/miniapp/api/builder/prepare", {"user_address": 123}),
            ("/miniapp/api/builder/prepare", {"user_address": "0xabc", "extra": 1}),
            ("/miniapp/api/builder/submit", {"pending_id": "p", "signature": 123}),
            ("/miniapp/api/pause", {"force": True}),
            ("/miniapp/api/session", {"user_id": 1}),
        ):
            bad = await client.post(path, json=payload, headers=_auth(777))
            assert bad.status == 400, (path, payload)
    finally:
        await client.close()


# --- S6 & P1-LIVE-FALLBACK: on-demand streams, fallback split, trailing flush, SHADOW ---


async def test_s6_on_demand_private_stream_attaches_on_subscribe_and_detaches_after_idle() -> None:
    now = [100.0]
    started_accounts: list[str] = []
    closed_listen_keys: list[str] = []

    class FakeStream:
        def __init__(self, **kwargs: Any) -> None:
            self.account_id = kwargs["account_id"]

        async def run(self, stop: asyncio.Event) -> None:
            started_accounts.append(self.account_id)
            await stop.wait()

    class FakeClient:
        async def close_listen_key(self, account_id: str) -> None:
            closed_listen_keys.append(account_id)

    rt_real = SimpleNamespace(account_id="f-real", execution_mode="REAL", client=FakeClient())
    rt_shadow = SimpleNamespace(account_id="f-shadow", execution_mode="SHADOW", client=object())

    class Registry:
        def __init__(self) -> None:
            self.items = {"f-real": rt_real, "f-shadow": rt_shadow}

        def snapshot(self):
            return tuple(self.items.values())

        def get(self, account_id: str):
            return self.items.get(account_id)

    app = SimpleNamespace(
        db=object(),
        cfg=SimpleNamespace(
            ws_user_base="wss://example.invalid/ws",
            listenkey_keepalive_min=50,
            symbol_whitelist=["btcusdt"],
        ),
        follower_registry=Registry(),
        follower_snapshots=SimpleNamespace(subscribe=lambda _cb: lambda: None),
        coordinator=SimpleNamespace(snapshot_follower=lambda _rt: asyncio.sleep(0)),
    )
    live = MiniAppLiveRuntime(
        app,  # type: ignore[arg-type]
        user_stream_factory=FakeStream,  # type: ignore[arg-type]
        follower_idle_ttl_s=60.0,
        clock=lambda: now[0],
    )
    live._quotes_live = True

    # 0 subscribers -> 0 private streams opened
    await live._sync_followers_once()
    assert started_accounts == []
    assert live._followers == {}

    # SHADOW subscriber immediately receives live health once quotes are live
    q_shadow, _ = live.hub.subscribe("f-shadow", user_id=2)
    await live._sync_followers_once()
    assert live.hub._health.get("f-shadow") == "live"
    assert live._followers == {}
    live.hub.unsubscribe("f-shadow", q_shadow)

    # REAL subscriber attaches private stream on demand
    q_real, _ = live.hub.subscribe("f-real", user_id=1)
    await live._sync_followers_once()
    await asyncio.sleep(0)
    await asyncio.sleep(0)
    assert started_accounts == ["f-real"]
    assert "f-real" in live._followers

    # Unsubscribe starts idle timer; still running before TTL
    live.hub.unsubscribe("f-real", q_real)
    now[0] += 30.0
    await live._sync_followers_once()
    assert "f-real" in live._followers

    # After 60s idle TTL, private stream detaches cleanly
    now[0] += 35.0
    await live._sync_followers_once()
    assert "f-real" not in live._followers
    assert closed_listen_keys == ["f-real"]

    # Seam B evict_account purges hub metadata and closes streams cleanly
    q_evict, _ = live.hub.subscribe("f-real", user_id=1)
    live.hub.publish_history("f-real")
    await live._sync_followers_once()
    await asyncio.sleep(0)
    await asyncio.sleep(0)
    assert await live.evict_account("f-real", close_code=4003) == 1
    assert "f-real" not in live._followers
    assert "f-real" not in live.hub._revisions
    assert "f-real" not in live.hub._health
    assert q_evict.get_nowait()["type"] in {"update", "_evict"}


async def test_runtime_replacement_keeps_ws_open_and_unpublish_evicts_4003() -> None:
    started_clients: list[object] = []
    closed_clients: list[str] = []

    class FakeStream:
        def __init__(self, **kwargs: Any) -> None:
            self.client = kwargs["client"]

        async def run(self, stop: asyncio.Event) -> None:
            started_clients.append(self.client)
            await stop.wait()

    class FakeClient:
        def __init__(self, label: str) -> None:
            self.label = label

        async def close_listen_key(self, _account_id: str) -> None:
            closed_clients.append(self.label)

    class FakeSocket:
        def __init__(self) -> None:
            self.closed = False
            self.close_calls: list[tuple[int, bytes]] = []

        async def close(self, *, code: int = 1000, message: bytes = b"") -> None:
            self.closed = True
            self.close_calls.append((code, message))

    rt_v1 = SimpleNamespace(account_id="f-1", execution_mode="REAL", client=FakeClient("v1"))
    rt_v2 = SimpleNamespace(account_id="f-1", execution_mode="REAL", client=FakeClient("v2"))

    class Registry:
        def __init__(self) -> None:
            self.items: dict[str, Any] = {"f-1": rt_v1}

        def snapshot(self):
            return tuple(self.items.values())

        def get(self, account_id: str):
            return self.items.get(account_id)

    registry = Registry()
    app = SimpleNamespace(
        db=object(),
        cfg=SimpleNamespace(
            ws_user_base="wss://example.invalid/ws",
            listenkey_keepalive_min=50,
            symbol_whitelist=["btcusdt"],
        ),
        follower_registry=registry,
        follower_snapshots=SimpleNamespace(subscribe=lambda _cb: lambda: None),
        coordinator=SimpleNamespace(snapshot_follower=lambda _rt: asyncio.sleep(0)),
    )
    live = MiniAppLiveRuntime(
        app,  # type: ignore[arg-type]
        user_stream_factory=FakeStream,  # type: ignore[arg-type]
        follower_idle_ttl_s=60.0,
    )
    live._quotes_live = True

    sock = FakeSocket()
    registered = await live.hub.register_socket(1, "f-1", sock)
    assert registered is not None
    queue, _ = registered

    await live._sync_followers_once()
    await asyncio.sleep(0)
    await asyncio.sleep(0)
    assert started_clients == [rt_v1.client]

    # publish_replacement() swaps FollowerRuntime in place: WS MUST stay open (no 4003),
    # old private stream stops & closes listenKey, new stream starts on replacement runtime.
    registry.items["f-1"] = rt_v2
    await live._sync_followers_once()
    await asyncio.sleep(0)
    await asyncio.sleep(0)
    assert not sock.closed
    assert sock.close_calls == []
    assert live.hub.has_subscribers("f-1")
    assert closed_clients == ["v1"]
    assert started_clients == [rt_v1.client, rt_v2.client]
    assert live._followers["f-1"].runtime is rt_v2
    while not queue.empty():
        evt = queue.get_nowait()
        assert evt.get("type") != "_evict"

    # Unpublishing the account (current is None) DOES evict the active WS with 4003.
    registry.items.pop("f-1")
    await live._sync_followers_once()
    assert sock.closed
    assert sock.close_calls == [(4003, b"account_disconnected")]
    assert not live.hub.has_subscribers("f-1")
    assert "f-1" not in live._followers
    assert "f-1" not in live.hub._revisions
    assert closed_clients == ["v1", "v2"]


async def test_sec06_ws_max_msg_size_rejects_oversized_frame() -> None:
    live = _StubLive()
    client = await _start_client(_settings(), _AppDouble(), live)
    try:
        ws = await client.ws_connect("/miniapp/api/live")
        await ws.send_str("x" * 2048)
        msg = await ws.receive(timeout=2.0)
        assert msg.type in {WSMsgType.CLOSE, WSMsgType.CLOSED}
        assert ws.close_code == 1009
    finally:
        await client.close()


async def test_p1_fallback_predicate_split_and_trailing_cadence_flush_and_first_completed() -> None:
    applied: list[dict[str, Decimal]] = []
    live = object.__new__(MiniAppLiveRuntime)
    live.app = SimpleNamespace(
        cfg=SimpleNamespace(
            ws_user_base="wss://example.invalid/ws",
            listenkey_keepalive_min=50,
            symbol_whitelist=["btcusdt"],
        ),
        follower_snapshots=SimpleNamespace(apply_mark_prices=applied.append),
        follower_registry=SimpleNamespace(get=lambda _aid: None),
        coordinator=SimpleNamespace(snapshot_follower=lambda _rt: asyncio.sleep(0)),
    )
    live.hub = MiniAppLiveHub()
    live._private_health = {"a": True}

    # Fallback quote recorded at t=100; at t=103 WS is silent (>5s) so fallback STILL polls
    # proactively, while unhealthy_quote_symbols stays empty (<12s) -> zero health flap!
    live._record_fallback_quotes({"btcusdt": Decimal("70000")}, at=100.0)
    assert live._needs_fallback_symbols(at=103.0) == ["BTCUSDT"]
    assert live._unhealthy_quote_symbols(at=103.0) == []
    assert live._unhealthy_quote_symbols(at=113.0) == ["BTCUSDT"]

    # Trailing cadence flush timer publishes quote buffered inside cadence window
    import copytradeaster.miniapp.live as live_module

    orig_cadence = live_module.MARK_RENDER_CADENCE_S
    live_module.MARK_RENDER_CADENCE_S = 0.05
    try:
        t0 = time.monotonic()
        live._queue_mark_prices({"btcusdt": Decimal("70000")}, at=t0)
        assert applied == [{"BTCUSDT": Decimal("70000")}]
        live._queue_mark_prices({"btcusdt": Decimal("70500")}, at=t0 + 0.01)
        assert len(applied) == 1
        await asyncio.sleep(0.09)
        assert applied[-1] == {"BTCUSDT": Decimal("70500")}
    finally:
        live._ensure_quotes().cancel_flush_timer()
        live_module.MARK_RENDER_CADENCE_S = orig_cadence

    # _run_follower returns cleanly on normal stream completion (FIRST_COMPLETED, no hang)
    class ReturningStream:
        def __init__(self, **_kwargs: Any) -> None:
            pass

        async def run(self, _stop: asyncio.Event) -> None:
            return

    live._user_stream_factory = ReturningStream
    rt = SimpleNamespace(account_id="a", client=object())
    await asyncio.wait_for(live._run_follower(rt, asyncio.Event()), timeout=1.0)
