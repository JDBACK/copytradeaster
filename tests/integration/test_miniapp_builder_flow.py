"""Full Mini App part-1 flow over the real HTTP stack against a fake exchange."""

from __future__ import annotations

from pathlib import Path
from typing import Any

import httpx
import pytest
from aiohttp.test_utils import TestClient, TestServer
from eth_account import Account
from eth_account.messages import encode_typed_data

from copytradeaster.app import App
from copytradeaster.application.adapters import build_stage2_composition
from copytradeaster.miniapp.server import create_miniapp_app
from copytradeaster.storage.database import Database
from copytradeaster.trading.leverage import PrepareReport
from tests.conftest import auth_headers, make_init_data, make_settings

BUILDER = "0x2576e9E40A9280721CC15c57BA2F2E1C1c536EF8"
EGRESS_IP = "203.0.113.7"
USER_WALLET = Account.create()
USER_ADDRESS = USER_WALLET.address
_BAL_JSON = [
    {
        "asset": "USDT",
        "balance": "1000",
        "crossWalletBalance": "1000",
        "crossUnPnl": "0",
        "availableBalance": "1000",
        "maxWithdrawAmount": "0",
    }
]
_POS_JSON = [
    {
        "symbol": "BTCUSDT",
        "positionAmt": "0",
        "entryPrice": "0",
        "markPrice": "65000",
        "leverage": 3,
        "liquidationPrice": "0",
        "marginType": "CROSSED",
        "positionSide": "BOTH",
        "unRealizedProfit": "0",
    }
]


class FakeExchange:
    def __init__(self) -> None:
        self.approvals: list[dict[str, str]] = []
        self.lose_next_approval_response = False

    def agent_for(self, user: str) -> dict[str, Any] | None:
        for p in self.approvals:
            if p.get("user") == user:
                return {
                    "agentAddress": p["agentAddress"],
                    "agentName": p.get("agentName", "copytradeaster"),
                    "expired": int(p["expired"]),
                    "ipWhitelist": f"{EGRESS_IP}/32",
                    "canRead": True,
                    "canSpotTrade": p["canSpotTrade"] == "true",
                    "canPerpTrade": p["canPerpTrade"] == "true",
                    "canWithdraw": p["canWithdraw"] == "true",
                }
        return None

    def builder_for(self, user: str) -> list[dict[str, str]]:
        return [
            {
                "userAddress": p["user"],
                "builderAddress": p["builder"],
                "builderName": p.get("builderName", "copytradeaster"),
                "maxFeeRate": p["maxFeeRate"],
            }
            for p in self.approvals
            if p.get("user") == user and p.get("builder")
        ]

    def handle(self, request: httpx.Request) -> httpx.Response:
        params, path = dict(request.url.params.items()), request.url.path
        if request.method == "POST" and path == "/fapi/v3/approveAgent":
            self.approvals.append(params)
            if self.lose_next_approval_response:
                self.lose_next_approval_response = False
                raise httpx.ReadTimeout(
                    "approveAgent response lost after remote acceptance", request=request
                )
            return httpx.Response(200, json={"code": 0, "msg": "ok"})
        if request.method != "GET":
            return httpx.Response(404, json={"code": -1, "msg": f"fake has no route for {path}"})
        static = {
            "/fapi/v3/balance": _BAL_JSON,
            "/fapi/v3/positionRisk": _POS_JSON,
            "/fapi/v3/openOrders": [],
            "/fapi/v3/positionSide/dual": {"dualSidePosition": False},
        }
        if path in static:
            return httpx.Response(200, json=static[path])
        if path == "/fapi/v3/agent":
            agent = self.agent_for(params.get("user", ""))
            return httpx.Response(
                200,
                json=agent
                or {"code": -2015, "msg": "Invalid API-key, IP, or permissions for action."},
            )
        if path == "/fapi/v3/builder":
            return httpx.Response(200, json=self.builder_for(params.get("user", "")))
        if path == "/fapi/v3/leverageBracket":
            sym = params.get("symbol", "BTCUSDT")
            return httpx.Response(
                200, json={"symbol": sym, "brackets": [{"bracket": 1, "initialLeverage": 75}]}
            )
        return httpx.Response(404, json={"code": -1, "msg": f"fake has no route for {path}"})


def _sign_prepared(prepared: dict[str, Any]) -> str:
    eip = prepared["eip712"]
    typed = encode_typed_data(
        domain_data=eip["domain"],
        message_types={"ApproveAgent": eip["types"]["ApproveAgent"]},
        message_data=eip["message"],
    )
    return Account.sign_message(typed, USER_WALLET.key).signature.hex()


async def _insert_approved_user(db: Database, user_id: int) -> None:
    await db.execute_write(
        "INSERT INTO telegram_users(telegram_user_id, chat_id, role, notifications_enabled, "
        "access_enabled, created_at, updated_at) "
        "VALUES (?, ?, 'USER', 1, 1, datetime('now'), datetime('now'))",
        (user_id, user_id),
    )


async def _post(client: TestClient, path: str, uid: int, body: dict[str, Any] | None = None):
    kw: dict[str, Any] = {"headers": auth_headers(uid)}
    if body is not None:
        kw["json"] = body
    return await client.post(f"/miniapp/api/{path}", **kw)


@pytest.fixture
async def env(db: Database, tmp_path: Path):
    settings = make_settings(
        tmp_path,
        name="test",
        encryption_key="11" * 32,
        builder_address=BUILDER,
        builder_name="copytradeaster",
        max_fee_rate="0.0001",
        aster_egress_ips=[EGRESS_IP],
        require_agent_ip_whitelist=True,
        position_mode="ONE_WAY",
        testnet_ip_whitelist_override=False,
        symbol_whitelist=["BTCUSDT", "ETHUSDT"],
    )
    app, exchange = App(settings, db=db), FakeExchange()

    class _StubLeverage:
        async def prepare_account(self, account_id: str, symbols: list[str]) -> PrepareReport:
            del account_id
            return PrepareReport(confirmed=dict.fromkeys(symbols, 75), failed={})

    app.leverage = _StubLeverage()
    app.http = httpx.AsyncClient(transport=httpx.MockTransport(exchange.handle))
    composition = build_stage2_composition(app, admin_ids=[999])
    client = TestClient(TestServer(create_miniapp_app(settings, composition.application)))
    await client.start_server()
    try:
        yield client, exchange, app, composition
    finally:
        await client.close()
        await app.stop()
        await app.http.aclose()


async def test_full_builder_flow_commits_paused_over_real_http_stack(env) -> None:
    client, exchange, app, composition = env
    other_wallet = Account.create().address

    req = await composition.application.submit_access_request(
        777, 777, username="follower", display_name="Follower"
    )
    decided = await composition.application.admin_decide_access(999, req.request_id, approve=True)
    assert decided.status.value == "APPROVED"

    resp = await _post(client, "session", 777)
    assert resp.status == 200
    session = await resp.json()
    assert session["access_state"] == "approved" and session["account_connected"] is False

    resp = await _post(client, "builder/prepare", 777, {"user_address": USER_ADDRESS})
    assert resp.status == 200
    prepared = await resp.json()
    assert prepared["signature_plan"] == "combined_approve_agent"
    assert prepared["builder_name"] == "copytradeaster"
    assert prepared["can_perp_trade"] is True and prepared["can_withdraw"] is False
    assert prepared["eip712"]["primaryType"] == "ApproveAgent"

    signature = _sign_prepared(prepared)
    resp = await _post(
        client,
        "builder/submit",
        777,
        {"pending_id": prepared["pending_id"], "signature": signature},
    )
    assert resp.status == 200, await resp.text()
    result = await resp.json()
    assert result["paused"] is True and result["account_id"] == "tg-777"
    assert result["position_mode"] == "ONE_WAY" and result["available_usdt"] == "1000"

    assert len(exchange.approvals) == 1
    ap = exchange.approvals[0]
    assert ap["user"] == USER_ADDRESS and ap["builder"] == BUILDER and ap["maxFeeRate"] == "0.0001"
    assert ap["builderName"] == "copytradeaster" and ap["canWithdraw"] == "false"
    assert ap["signatureChainId"] == "56" and ap["signature"] == signature.removeprefix("0x")

    ident = app.credentials.identity("tg-777")
    assert ident.user.lower() == USER_ADDRESS.lower()
    assert ident.signer.lower() == ap["agentAddress"].lower()

    resp = await _post(client, "dashboard", 777)
    assert resp.status == 200
    dashboard = await resp.json()
    assert dashboard["copy_state"] == "paused"
    assert dashboard["account_masked"] == result["account_masked"]

    assert (await _post(client, "pause", 777)).status == 200

    resp = await _post(client, "builder/prepare", 777, {"user_address": other_wallet})
    assert resp.status == 400 and (await resp.json())["error"] == "owner_conflict"

    assert (await _post(client, "resume", 777, {})).status == 409

    prep_conf = await _post(client, "confirmation/begin", 777, {"action": "resume"})
    assert prep_conf.status == 200
    tok = (await prep_conf.json())["token"]
    resp = await _post(client, "resume", 777, {"confirmation": {"token": tok, "action": "resume"}})
    assert resp.status in {403, 409, 503}

    resp = await _post(client, "session", 778)
    assert (await resp.json())["account_connected"] is False


async def test_session_rejects_wrong_token_signature(env) -> None:
    client, *_ = env
    forged = make_init_data(user_id=777).replace("hash=", "hash=deadbeef")
    resp = await client.post("/miniapp/api/session", headers={"X-Telegram-Init-Data": forged})
    assert resp.status == 401


async def test_remote_accepted_response_loss_recovers_without_second_signature(env) -> None:
    client, exchange, app, _ = env
    uid = 779
    await _insert_approved_user(app.db, uid)

    prep = await _post(client, "builder/prepare", uid, {"user_address": USER_ADDRESS})
    assert prep.status == 200
    prepared = await prep.json()

    premature = await _post(client, "builder/resume-attempt", uid, {})
    assert premature.status == 400
    assert (await premature.json())["error"] == "approval_signature_required"

    exchange.lose_next_approval_response = True
    submit = await _post(
        client,
        "builder/submit",
        uid,
        {"pending_id": prepared["pending_id"], "signature": _sign_prepared(prepared)},
    )
    assert submit.status == 400 and (await submit.json())["error"] == "approval_status_unknown"
    assert len(exchange.approvals) == 1

    session = await _post(client, "session", uid)
    assert session.status == 200
    body = await session.json()
    assert body["connection_state"] == "onboarding" and body["onboarding_state"] == "APPROVAL_SENT"

    recovered = await _post(client, "builder/resume-attempt", uid, {})
    assert recovered.status == 200, await recovered.text()
    result = await recovered.json()
    assert result["account_id"] == f"tg-{uid}" and result["paused"] is True
    assert len(exchange.approvals) == 1
    assert app.credentials.identity(f"tg-{uid}").user.lower() == USER_ADDRESS.lower()


async def test_miniapp_session_recovery_required_and_recover_endpoint(env) -> None:
    client, _, app, _ = env
    await _insert_approved_user(app.db, 888)

    prep = await _post(client, "builder/prepare", 888, {"user_address": USER_ADDRESS})
    assert prep.status == 200
    prepared = await prep.json()
    sub = await _post(
        client,
        "builder/submit",
        888,
        {"pending_id": prepared["pending_id"], "signature": _sign_prepared(prepared)},
    )
    assert sub.status == 200
    app.follower_registry._by_id.pop("tg-888", None)
    app.follower_registry._snapshot = tuple(app.follower_registry._by_id.values())

    sess = await _post(client, "session", 888)
    assert sess.status == 200 and (await sess.json())["account_connected"] is False

    rec_resp = await _post(client, "builder/recover", 888, {})
    assert rec_resp.status == 200
    rec = await rec_resp.json()
    assert rec["connection_state"] == "connected" and rec["account_connected"] is True
    assert app.follower_registry.get("tg-888") is not None
