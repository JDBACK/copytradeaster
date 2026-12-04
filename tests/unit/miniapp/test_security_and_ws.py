from __future__ import annotations

import asyncio
import logging
import time
from decimal import Decimal
from types import SimpleNamespace
from typing import Any

import pytest
from aiohttp import WSCloseCode, web
from aiohttp.test_utils import TestClient, TestServer, make_mocked_request

import copytradeaster.miniapp.live as live_module
from copytradeaster.miniapp.live import (
    LiveGrant,
    LiveTicketRateLimitError,
    LiveTicketStore,
    MiniAppLiveHub,
    MiniAppLiveRuntime,
)
from copytradeaster.miniapp.server import APP_KEEPALIVE_TIMEOUT_S
from copytradeaster.miniapp.transport import (
    RateLimitConfig,
    client_ip,
    host_matches_allowlist,
    is_loopback_host,
    resolve_identity,
)
from copytradeaster.miniapp.ws import build_ws_handlers
from tests.conftest import BOT_TOKEN, auth_headers, make_init_data, make_settings
from tests.unit.miniapp.conftest import (
    MiniAppFake,
    assert_ws_closed,
    make_custom_init_data,
    make_live_runtime,
    miniapp_client,
    post_json,
    ws_auth,
)


class _StubLive:
    def __init__(
        self, *, max_per_user: int = 4, max_global: int = 64, max_tickets_per_user: int = 8
    ) -> None:
        self.hub = MiniAppLiveHub(max_per_user=max_per_user, max_global=max_global, max_pre_auth=16)
        self.tickets = LiveTicketStore(max_per_user=max_tickets_per_user)
        self.access_enabled, self.issue_error = True, None

    async def issue_ticket(self, user_id: int) -> dict[str, Any] | None:
        if self.issue_error is not None:
            raise self.issue_error
        if not self.access_enabled:
            return None
        tok = await self.tickets.issue(LiveGrant(user_id, f"acct-{user_id}"))
        return {"ticket": tok, "expires_in": int(self.tickets.ttl_s)}

    async def consume_ticket(self, token: str) -> LiveGrant | None:
        grant = await self.tickets.consume(token)
        return grant if grant is not None and self.access_enabled else None

    async def evict_user(self, user_id: int, close_code: int = 4003) -> int:
        await self.tickets.purge_user(user_id)
        return await self.hub.evict_user(user_id, close_code=close_code)

    async def evict_account(self, account_id: str, close_code: int = 4003) -> int:
        await self.tickets.purge_account(account_id)
        return await self.hub.evict_account(account_id, close_code=close_code)


async def _ticket(client: TestClient, user_id: int) -> str:
    st, body = await post_json(client, "live-ticket", {}, user_id=user_id)
    assert st == 200
    return body["ticket"]


def _lifecycle_runtime(
    items: dict[str, Any], *, started: list[Any], stream_attr: str = "account_id", clock: Any = None
) -> tuple[MiniAppLiveRuntime, Any]:
    class FakeStream:
        def __init__(self, **kw: Any) -> None:
            self.target = kw[stream_attr]

        async def run(self, stop: asyncio.Event) -> None:
            started.append(self.target)
            await stop.wait()

    registry = SimpleNamespace(items=items, snapshot=lambda: tuple(items.values()), get=items.get)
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
    kw: dict[str, Any] = {"user_stream_factory": FakeStream, "follower_idle_ttl_s": 60.0}
    if clock is not None:
        kw["clock"] = clock
    live = MiniAppLiveRuntime(app, **kw)
    live._quotes_live = True
    return live, registry


async def test_sec01_live_ticket_failure_logs_only_exception_class(caplog) -> None:
    live = _StubLive()
    live.issue_error = RuntimeError("https://secret-upstream.example?signature=deadbeef")
    async with miniapp_client(live=live) as c:
        with caplog.at_level(logging.WARNING):
            assert (await post_json(c, "live-ticket", {}))[0] == 503
        rendered = "\n".join(r.getMessage() for r in caplog.records)
        assert (
            "RuntimeError" in rendered
            and "deadbeef" not in rendered
            and "secret-upstream" not in rendered
        )
        assert all(r.exc_info is None for r in caplog.records)


@pytest.mark.parametrize(
    ("header_name", "header_val"),
    [
        ("X-Forwarded-For", "1.2.3.4"),
        ("CF-Connecting-IP", "1.2.3.4"),
        ("Forwarded", "for=1.2.3.4"),
        ("X-Real-IP", "1.2.3.4"),
        ("CF-Ray", "abc123"),
    ],
)
async def test_sec04_dev_unsigned_rejects_any_proxy_header(header_name, header_val) -> None:
    cfg = make_settings(miniapp_dev_unsigned=True, miniapp_dev_user_id=777)
    async with miniapp_client(cfg) as c:
        assert (
            await post_json(
                c, "dashboard", {}, headers={"X-Dev-User-Id": "777", header_name: header_val}
            )
        )[0] == 401


async def test_sec04_dev_unsigned_rejects_public_url_and_non_loopback_bind() -> None:
    for cfg in (
        make_settings(miniapp_public_url="https://app.example.com").model_copy(
            update={"miniapp_dev_unsigned": True, "miniapp_dev_user_id": 777}
        ),
        make_settings().model_copy(
            update={
                "miniapp_bind_host": "0.0.0.0",
                "miniapp_dev_unsigned": True,
                "miniapp_dev_user_id": 777,
            }
        ),
    ):
        async with miniapp_client(cfg) as c:
            assert (await post_json(c, "dashboard", {}, headers={"X-Dev-User-Id": "777"}))[0] == 401


async def test_sec05_and_sec15_headers_on_errors_redirects_hsts_dotfiles_and_host(tmp_path) -> None:
    (tmp_path / "index.html").write_text("<html>ok</html>", encoding="utf-8")
    (tmp_path / ".env").write_text("SECRET=1", encoding="utf-8")
    (tmp_path / ".vite").mkdir()
    (tmp_path / ".vite" / "manifest.json").write_text("{}", encoding="utf-8")

    cfg = make_settings(miniapp_static_dir=tmp_path, miniapp_public_url="https://mini.example.com")
    async with miniapp_client(cfg) as c:
        redir = await c.get("/", allow_redirects=False)
        assert redir.status == 302 and redir.headers["X-Content-Type-Options"] == "nosniff"
        assert redir.headers["Referrer-Policy"] == "no-referrer"
        assert "camera=()" in redir.headers["Permissions-Policy"]
        assert redir.headers["Cross-Origin-Resource-Policy"] == "same-origin"
        assert "max-age=31536000" in redir.headers["Strict-Transport-Security"]

        missing = await c.get("/miniapp/assets/missing.js")
        assert missing.status == 404 and missing.headers["X-Content-Type-Options"] == "nosniff"
        assert "no-store" in missing.headers["Cache-Control"]

        bad_method = await c.delete("/miniapp/api/dashboard")
        assert (
            bad_method.status == 405 and bad_method.headers["X-Content-Type-Options"] == "nosniff"
        )
        assert (
            "no-store" in bad_method.headers["Cache-Control"]
            and bad_method.headers["Pragma"] == "no-cache"
        )

        api_resp = await c.post("/miniapp/api/dashboard", json={}, headers=auth_headers())
        assert api_resp.status == 200 and api_resp.headers["Cache-Control"] == "no-store, max-age=0"
        assert api_resp.headers["Pragma"] == "no-cache"

        for dot in ("/.env", "/miniapp/.env", "/miniapp/.vite/manifest.json", "/miniapp/%2eenv"):
            r = await c.get(dot)
            assert r.status == 404 and r.headers["X-Content-Type-Options"] == "nosniff"

        for bad_host in (
            "evil.attacker.invalid",
            "127.0.0.1:evil.com",
            "[::1]evil.com",
            "[::1]:abc",
            "127.0.0.1:99999",
            "127.0.0.1:0",
            "127.0.0.1:",
            "mini.example.com:8443",
        ):
            assert not is_loopback_host(bad_host) and not host_matches_allowlist(bad_host, cfg)
            r = await c.post(
                "/miniapp/api/dashboard", json={}, headers={**auth_headers(), "Host": bad_host}
            )
            assert r.status == 400 and (await r.json())["error"] == "invalid_host"
            assert r.headers["X-Content-Type-Options"] == "nosniff"

        for lb in ("127.0.0.1", "127.0.0.1:8080", "localhost:5173", "[::1]", "[::1]:8080"):
            assert is_loopback_host(lb) and host_matches_allowlist(lb, cfg)

        for pub in ("mini.example.com", "mini.example.com:443"):
            assert (await post_json(c, "dashboard", {}, headers={**auth_headers(), "Host": pub}))[
                0
            ] == 200

    assert APP_KEEPALIVE_TIMEOUT_S == 15.0


def test_sec15_client_ip_trusts_proxy_headers_only_from_loopback_with_public_url() -> None:
    pub, local = (
        make_settings(miniapp_public_url="https://mini.example.com"),
        make_settings(miniapp_public_url=""),
    )
    loop = SimpleNamespace(
        remote="127.0.0.1",
        headers={"CF-Connecting-IP": "203.0.113.10", "X-Forwarded-For": "198.51.100.1"},
    )
    assert client_ip(loop, pub) == "203.0.113.10" and client_ip(loop, local) == "127.0.0.1"
    remote = SimpleNamespace(remote="192.0.2.50", headers={"CF-Connecting-IP": "203.0.113.10"})
    assert client_ip(remote, pub) == "192.0.2.50"


async def test_sec06_ws_first_frame_auth_rejects_query_ticket_and_post_auth_frames() -> None:
    live = _StubLive()
    async with miniapp_client(live=live) as c:
        ticket = await _ticket(c, 777)
        bad_q = await c.get(f"/miniapp/api/live?ticket={ticket}")
        assert bad_q.status == 400 and (await bad_q.json())["error"] == "invalid_auth_transport"

        ws, hello = await ws_auth(c, ticket)
        assert hello["type"] == "hello" and hello["revision"] == 0
        live.hub.publish_history("acct-777")
        update = await ws.receive_json(timeout=2.0)
        assert update["type"] == "update" and update["resources"] == ["history"]

        await ws.send_str("unexpected-client-frame")
        await assert_ws_closed(ws, WSCloseCode.POLICY_VIOLATION)


async def test_sec06_ws_invalid_ticket_and_timeout_close_with_4001() -> None:
    handlers = build_ws_handlers(make_settings(), _StubLive(), auth_timeout_s=0.1)
    app = web.Application()
    app.router.add_get("/miniapp/api/live", handlers["live_socket"])
    c = TestClient(TestServer(app))
    await c.start_server()
    try:
        ws_bad = await c.ws_connect("/miniapp/api/live")
        await ws_bad.send_json({"type": "auth", "ticket": "bogus-ticket"})
        await assert_ws_closed(ws_bad, 4001)
        await assert_ws_closed(await c.ws_connect("/miniapp/api/live"), 4001)
    finally:
        await c.close()


async def test_sec06_ws_origin_validation_and_per_user_and_ticket_caps() -> None:
    live = _StubLive(max_per_user=2, max_global=4, max_tickets_per_user=2)
    cfg, origin = (
        make_settings(miniapp_public_url="https://mini.example.com"),
        {"Origin": "https://mini.example.com"},
    )
    async with miniapp_client(cfg, live=live) as c:
        bad = await c.get("/miniapp/api/live", headers={"Origin": "https://evil.example.com"})
        assert bad.status == 403 and (await bad.json())["error"] == "invalid_origin"
        for hdrs in ({"CF-Connecting-IP": "203.0.113.5"}, {"Sec-Fetch-Mode": "websocket"}):
            assert (await c.get("/miniapp/api/live", headers=hdrs)).status == 403

        t1, t2 = await _ticket(c, 10), await _ticket(c, 10)
        st, ov = await post_json(c, "live-ticket", {}, user_id=10)
        assert st == 429 and ov["error"] == "too_many_tickets"
        assert await live.tickets.consume(await _ticket(c, 20)) == LiveGrant(20, "acct-20")

        ws1, h1 = await ws_auth(c, t1, headers=origin)
        ws2, h2 = await ws_auth(c, t2, headers=origin)
        ws3, h3 = await ws_auth(c, await _ticket(c, 10), headers=origin)
        assert h1["type"] == h2["type"] == h3["type"] == "hello"
        await assert_ws_closed(ws1, 4009)

        t4 = await _ticket(c, 10)
        assert await live.evict_user(10, close_code=4003) == 2
        await assert_ws_closed(ws2, 4003)
        await assert_ws_closed(ws3, 4003)
        assert await live.tickets.consume(t4) is None


async def test_sec06_ticket_store_global_cap_never_evicts_other_users() -> None:
    store = LiveTicketStore(max_pending=2, max_per_user=2)
    victim = await store.issue(LiveGrant(1, "acct-1"))
    await store.issue(LiveGrant(2, "acct-2"))
    with pytest.raises(LiveTicketRateLimitError):
        await store.issue(LiveGrant(3, "acct-3"))
    assert await store.consume(victim) == LiveGrant(1, "acct-1")


async def test_sec07_client_log_requires_authorization_logs_info_and_accepts_new_events(
    caplog,
) -> None:
    app_double = MiniAppFake(allowed=False)
    async with miniapp_client(app_double=app_double) as c:
        assert (
            await post_json(
                c,
                "client-log",
                {"level": "error", "event": "reauthorize_prepare_failed", "code": "x"},
            )
        )[0] == 403
        app_double.allowed = True
        events = (
            "reauthorize_prepare_failed",
            "reauthorize_submit_failed",
            "attempt_recovery_failed",
        )
        with caplog.at_level(logging.INFO):
            for evt in events:
                assert (
                    await post_json(
                        c,
                        "client-log",
                        {"level": "error", "event": evt, "code": "err_1", "detail": "ok"},
                    )
                )[0] == 200
        info = [
            r
            for r in caplog.records
            if r.levelno == logging.INFO and "client_event" in r.getMessage()
        ]
        warn = [
            r
            for r in caplog.records
            if r.levelno >= logging.WARNING and "client_event" in r.getMessage()
        ]
        assert len(info) == 3 and warn == []
        joined = "\n".join(r.getMessage() for r in info)
        for evt in events:
            assert f"event={evt}" in joined


async def test_sec07_tiered_rate_limits_and_refresh_cooldown() -> None:
    now = [100.0]
    rl_cfg = RateLimitConfig(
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
    async with miniapp_client(rate_limits=rl_cfg) as c:
        assert (await c.post("/miniapp/api/dashboard")).status == 401
        assert (await c.post("/miniapp/api/dashboard")).status == 401
        rl = await c.post("/miniapp/api/dashboard")
        assert rl.status == 429 and "Retry-After" in rl.headers

        assert (await post_json(c, "dashboard", {"refresh": True}))[0] == 200
        assert (await post_json(c, "positions", {"refresh": True}))[0] == 200
        assert (await post_json(c, "dashboard", {"refresh": True}))[0] == 429
        now[0] += 5.1
        assert (await post_json(c, "dashboard", {"refresh": True}))[0] == 200
        for _ in range(5):
            assert (await post_json(c, "dashboard", {}, user_id=778))[0] == 200
        assert (await post_json(c, "dashboard", {}, user_id=778))[0] == 429


async def test_sec11_strict_init_data_and_follower_only_confirmations() -> None:
    app_double = MiniAppFake()
    async with miniapp_client(
        app_double=app_double, rate_limits=RateLimitConfig(mutation_burst=30)
    ) as c:
        for bad_init in (
            make_custom_init_data(BOT_TOKEN, 777, extra_pairs=[("auth_date", "1")]),
            make_custom_init_data(BOT_TOKEN, 777, is_bot=True),
            make_custom_init_data(BOT_TOKEN, 0),
        ):
            assert (
                await post_json(c, "dashboard", {}, headers={"X-Telegram-Init-Data": bad_init})
            )[0] == 401

        huge = make_init_data(BOT_TOKEN, 777) + "&pad=" + ("a" * 9000)
        assert (
            resolve_identity(
                make_mocked_request(
                    "POST", "/miniapp/api/dashboard", headers={"X-Telegram-Init-Data": huge}
                ),
                make_settings(),
            )
            is None
        )
        assert (
            await c.post("/miniapp/api/dashboard", json={}, headers={"X-Telegram-Init-Data": huge})
        ).status in {400, 401}

        forbidden = ("emergency", "global_pause", "global_resume", "global_emergency")
        for action in forbidden:
            assert (await post_json(c, "confirmation/begin", {"action": action}))[0] == 403
            assert (
                await post_json(
                    c,
                    "confirmation/confirm",
                    {"confirmation": {"token": "tok-1", "action": action}},
                )
            )[0] == 403
        assert app_double.begin_calls == [] and app_double.confirm_calls == []

        for action in ("resume", "disconnect"):
            assert (await post_json(c, "confirmation/begin", {"action": action}))[0] == 200
        for action in forbidden:
            assert (
                await post_json(c, "resume", {"confirmation": {"token": "tok-1", "action": action}})
            )[0] == 403
        assert (
            await post_json(
                c, "resume", {"confirmation": {"token": "tok-1", "action": "disconnect"}}
            )
        )[0] == 400
        assert app_double.resume_calls == []
        assert (
            await post_json(c, "resume", {"confirmation": {"token": "tok-1", "action": "resume"}})
        )[0] == 200
        assert len(app_double.resume_calls) == 1


async def test_sec16_drops_query_refresh_and_enforces_strict_json_bodies() -> None:
    app_double = MiniAppFake()
    async with miniapp_client(app_double=app_double) as c:
        assert (await post_json(c, "dashboard?refresh=true"))[0] == 200
        assert (await post_json(c, "positions?refresh=1"))[0] == 200
        assert app_double.dashboard_refresh_calls == [(777, False)]
        assert app_double.positions_refresh_calls == [(777, False)]

        for path, payload in (
            ("dashboard", {"refresh": True, "extra": 1}),
            ("positions", {"refresh": "true"}),
            ("builder/prepare", {"user_address": 123}),
            ("builder/prepare", {"user_address": "0xabc", "extra": 1}),
            ("builder/submit", {"pending_id": "p", "signature": 123}),
            ("pause", {"force": True}),
            ("session", {"user_id": 1}),
        ):
            assert (await post_json(c, path, payload))[0] == 400, (path, payload)


async def test_s6_on_demand_private_stream_attaches_on_subscribe_and_detaches_after_idle() -> None:
    now, started, closed = [100.0], [], []

    class FakeClient:
        async def close_listen_key(self, aid: str) -> None:
            closed.append(aid)

    items = {
        "f-real": SimpleNamespace(account_id="f-real", execution_mode="REAL", client=FakeClient()),
        "f-shadow": SimpleNamespace(
            account_id="f-shadow", execution_mode="SHADOW", client=object()
        ),
    }
    live, _ = _lifecycle_runtime(items, started=started, clock=lambda: now[0])

    await live._sync_followers_once()
    assert started == [] and live._followers == {}

    q_shadow, _ = live.hub.subscribe("f-shadow", user_id=2)
    await live._sync_followers_once()
    assert live.hub._health.get("f-shadow") == "live" and live._followers == {}
    live.hub.unsubscribe("f-shadow", q_shadow)

    q_real, _ = live.hub.subscribe("f-real", user_id=1)
    await live._sync_followers_once()
    await asyncio.sleep(0)
    await asyncio.sleep(0)
    assert started == ["f-real"] and "f-real" in live._followers

    live.hub.unsubscribe("f-real", q_real)
    now[0] += 30.0
    await live._sync_followers_once()
    assert "f-real" in live._followers
    now[0] += 35.0
    await live._sync_followers_once()
    assert "f-real" not in live._followers and closed == ["f-real"]

    q_evict, _ = live.hub.subscribe("f-real", user_id=1)
    live.hub.publish_history("f-real")
    await live._sync_followers_once()
    await asyncio.sleep(0)
    await asyncio.sleep(0)
    assert await live.evict_account("f-real", close_code=4003) == 1
    assert (
        "f-real" not in live._followers
        and "f-real" not in live.hub._revisions
        and "f-real" not in live.hub._health
    )
    assert q_evict.get_nowait()["type"] in {"update", "_evict"}


async def test_runtime_replacement_keeps_ws_open_and_unpublish_evicts_4003() -> None:
    started_clients, closed_clients = [], []

    class FakeClient:
        def __init__(self, label: str) -> None:
            self.label = label

        async def close_listen_key(self, _aid: str) -> None:
            closed_clients.append(self.label)

    class FakeSocket:
        def __init__(self) -> None:
            self.closed, self.close_calls = False, []

        async def close(self, *, code: int = 1000, message: bytes = b"") -> None:
            self.closed = True
            self.close_calls.append((code, message))

    rt_v1 = SimpleNamespace(account_id="f-1", execution_mode="REAL", client=FakeClient("v1"))
    rt_v2 = SimpleNamespace(account_id="f-1", execution_mode="REAL", client=FakeClient("v2"))
    live, registry = _lifecycle_runtime(
        {"f-1": rt_v1}, started=started_clients, stream_attr="client"
    )

    sock = FakeSocket()
    registered = await live.hub.register_socket(1, "f-1", sock)
    assert registered is not None
    queue, _ = registered

    await live._sync_followers_once()
    await asyncio.sleep(0)
    await asyncio.sleep(0)
    assert started_clients == [rt_v1.client]

    registry.items["f-1"] = rt_v2
    await live._sync_followers_once()
    await asyncio.sleep(0)
    await asyncio.sleep(0)
    assert not sock.closed and sock.close_calls == [] and live.hub.has_subscribers("f-1")
    assert closed_clients == ["v1"] and started_clients == [rt_v1.client, rt_v2.client]
    assert live._followers["f-1"].runtime is rt_v2
    while not queue.empty():
        assert queue.get_nowait().get("type") != "_evict"

    registry.items.pop("f-1")
    await live._sync_followers_once()
    assert sock.closed and sock.close_calls == [(4003, b"account_disconnected")]
    assert (
        not live.hub.has_subscribers("f-1")
        and "f-1" not in live._followers
        and "f-1" not in live.hub._revisions
    )
    assert closed_clients == ["v1", "v2"]


async def test_sec06_ws_max_msg_size_rejects_oversized_frame() -> None:
    async with miniapp_client(live=_StubLive()) as c:
        ws = await c.ws_connect("/miniapp/api/live")
        await ws.send_str("x" * 2048)
        await assert_ws_closed(ws, 1009)


async def test_p1_fallback_predicate_split_and_trailing_cadence_flush_and_first_completed(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    applied: list[dict[str, Decimal]] = []
    live = make_live_runtime(
        whitelist=["btcusdt"],
        private_health={"a": True},
        apply_mark_prices=applied.append,
        registry=SimpleNamespace(get=lambda _aid: None),
        coordinator=SimpleNamespace(snapshot_follower=lambda _rt: asyncio.sleep(0)),
    )
    live._record_fallback_quotes({"btcusdt": Decimal("70000")}, at=100.0)
    assert live._needs_fallback_symbols(at=103.0) == ["BTCUSDT"]
    assert live._unhealthy_quote_symbols(at=103.0) == []
    assert live._unhealthy_quote_symbols(at=113.0) == ["BTCUSDT"]

    monkeypatch.setattr(live_module, "MARK_RENDER_CADENCE_S", 0.05)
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

    class ReturningStream:
        def __init__(self, **_kw: Any) -> None:
            pass

        async def run(self, _stop: asyncio.Event) -> None:
            return

    live._user_stream_factory = ReturningStream
    await asyncio.wait_for(
        live._run_follower(SimpleNamespace(account_id="a", client=object()), asyncio.Event()),
        timeout=1.0,
    )
