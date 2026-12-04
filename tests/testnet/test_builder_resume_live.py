"""Signed Aster Testnet + Mini App HTTP pause/resume scenarios (L7-L8)."""

from __future__ import annotations

import asyncio
import time
from collections.abc import Awaitable, Callable
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from pathlib import Path
from typing import Any

import httpx
import pytest
from aiohttp.test_utils import TestClient, TestServer

from copytradeaster.application.models import CopyState, SystemState
from copytradeaster.application.service import UserApplicationService
from copytradeaster.aster.rate_limits import RateLimits
from copytradeaster.aster.trading_api import AsterClient, AsterError
from copytradeaster.config import Settings
from copytradeaster.credentials.service import SqliteCredentials
from copytradeaster.domain.models import AccountState, PositionKey, PositionState, RiskPolicy
from copytradeaster.miniapp.server import create_miniapp_app
from copytradeaster.onboarding.direct import validate_agent_permissions
from copytradeaster.onboarding.errors import OnboardingError, OnboardingErrorCode
from copytradeaster.onboarding.models import DirectOnboardingConfig
from copytradeaster.storage.database import Database
from copytradeaster.storage.repositories import (
    AgentValidation,
    NonceStore,
    SettingsRepo,
    TelegramUserRepo,
)
from tests.conftest import BOT_TOKEN, auth_headers, make_init_data
from tests.testnet.support.builder_live import (
    UNKNOWN_READ_CODES,
    best_effort_flatten,
    ensure_testnet_guard,
    load_api_wallet_section,
)

pytestmark = pytest.mark.testnet

USER_TG_ID = 777_000_103
USER_SECTION = "copyc2"


class LiveSignedRuntime:
    testnet = True
    ready = True

    def __init__(
        self,
        db: Database,
        cfg: Settings,
        credentials: SqliteCredentials,
        client: AsterClient,
        account_id: str,
    ) -> None:
        self.db, self.cfg, self.credentials = db, cfg, credentials
        self.settings, self.client, self.account_id = SettingsRepo(db), client, account_id
        self.snapshot: AccountState | None = None
        self.actions: list[str] = []
        self.signed_reads = self.permission_reads = 0

    async def _retry_read(self, call: Callable[[], Awaitable[Any]]) -> Any:
        for attempt in range(8):
            try:
                result = await call()
                self.signed_reads += 1
                return result
            except AsterError as exc:
                if exc.code not in UNKNOWN_READ_CODES or attempt == 7:
                    raise
                await asyncio.sleep(min(0.5 * (attempt + 1), 1.5))
        raise AssertionError("unreachable signed-read retry state")

    def _require(self, account_id: str) -> None:
        if account_id != self.account_id:
            raise KeyError(account_id)

    async def is_account_registered(self, account_id: str) -> bool:
        return account_id == self.account_id

    async def account_version(self, account_id: str) -> str | None:
        if account_id != self.account_id:
            return None
        return f"live:{self.credentials.identity(account_id).signer.casefold()}"

    async def cached_snapshot(self, account_id: str) -> AccountState | None:
        return self.snapshot if account_id == self.account_id else None

    async def refresh_snapshot(self, account_id: str) -> AccountState:
        self._require(account_id)
        balances = await self._retry_read(lambda: self.client.balance(account_id))
        positions_raw = await self._retry_read(lambda: self.client.position_risk(account_id))
        orders = await self._retry_read(
            lambda: self.client.open_orders(account_id, symbol="BTCUSDT")
        )
        available = next((b.available_balance for b in balances if b.asset == "USDT"), Decimal(0))
        positions: dict[PositionKey, PositionState] = {}
        leverages: dict[str, set[int]] = {}
        for p in positions_raw:
            if p.leverage > 0:
                leverages.setdefault(p.symbol, set()).add(p.leverage)
            if p.position_amt != 0:
                key = PositionKey(p.symbol, p.position_side)
                positions[key] = PositionState(
                    key,
                    p.position_amt,
                    p.entry_price,
                    p.leverage,
                    p.mark_price,
                    p.liquidation_price,
                )
        self.snapshot = AccountState(
            account_id=account_id,
            available_usdt=available,
            positions=positions,
            open_orders=[o.model_dump() for o in orders],
            symbol_leverages={s: next(iter(v)) for s, v in leverages.items() if len(v) == 1},
        )
        self.actions.append("fresh_snapshot")
        return self.snapshot

    async def refresh_agent_permission(self, account_id: str) -> AgentValidation:
        agent = await self._retry_read(lambda: self.client.agent(account_id))
        self.permission_reads += 1
        checked_at_ms = int(time.time() * 1000)
        signer = self.credentials.identity(account_id).signer
        cfg = DirectOnboardingConfig(
            require_agent_ip_whitelist=self.cfg.require_agent_ip_whitelist,
            expected_egress_ips=tuple(self.cfg.aster_egress_ips),
        )
        status = "VALID"
        try:
            validated = validate_agent_permissions(agent, signer, cfg, checked_at_ms=checked_at_ms)
        except OnboardingError as exc:
            if (
                exc.code is not OnboardingErrorCode.AGENT_IP_WHITELIST
                or not self.cfg.testnet_ip_whitelist_override
            ):
                raise
            relaxed = DirectOnboardingConfig(require_agent_ip_whitelist=False)
            validated = validate_agent_permissions(
                agent, signer, relaxed, checked_at_ms=checked_at_ms
            )
            status = "VALID_OVERRIDE"
        return AgentValidation(
            signer_address=validated.signer_address,
            can_read=True,
            can_perp_trade=True,
            can_withdraw=False,
            expired_ms=validated.expired_ms,
            ip_whitelist=validated.ip_whitelist,
            status=status,
            checked_at=datetime.fromtimestamp(checked_at_ms / 1000, tz=UTC).isoformat(),
        )

    async def permission_override_allowed(self, account_id: str) -> bool:
        return account_id == self.account_id and self.cfg.testnet_ip_whitelist_override

    async def validate_resume_safety(self, account_id: str, snapshot: AccountState) -> None:
        if account_id != self.account_id or snapshot.account_id != account_id:
            raise RuntimeError("wrong live account snapshot")
        if snapshot.open_orders or any(p.qty != 0 for p in snapshot.positions.values()):
            raise RuntimeError("live Testnet account must be flat before resume")
        self.actions.append("resume_safety_checked")

    async def pause_account(self, account_id: str) -> None:
        self._require(account_id)
        self.actions.append("paused")

    async def resume_account(self, account_id: str) -> None:
        self._require(account_id)
        self.actions.append("resumed")

    async def reconcile_account(self, account_id: str) -> None:
        self._require(account_id)
        self.actions.append("reconciled")

    async def master_has_open_positions(self) -> bool:
        return False


@pytest.fixture
def test_settings(tmp_path: Path) -> Settings:
    cfg = Settings(
        db_path=tmp_path / "live_resume.sqlite3",
        log_path=tmp_path / "live.log",
        builder_name="copytradeaster",
        max_fee_rate="0.0001",
        telegram_bot_token=BOT_TOKEN,
        testnet_ip_whitelist_override=True,
    )
    ensure_testnet_guard(cfg.rest_base_url, 714, cfg.registration_chain_id)
    return cfg


@pytest.fixture
async def live_http_env(test_settings):
    async with (
        Database(test_settings.db_path) as db,
        httpx.AsyncClient(timeout=httpx.Timeout(25.0)) as http,
    ):
        await db.migrate()
        user_address, signer_address, signer_key = load_api_wallet_section(USER_SECTION)
        account_id = f"tg-{USER_TG_ID}"
        creds = SqliteCredentials(db, test_settings.encryption_key_bytes())
        now = datetime.now(UTC)
        validation = AgentValidation(
            signer_address=signer_address,
            can_read=True,
            can_perp_trade=True,
            can_withdraw=False,
            ip_whitelist="testnet-live-override",
            status="VALID_OVERRIDE",
            expired_ms=int((now + timedelta(days=30)).timestamp() * 1000),
            checked_at=(now - timedelta(hours=1)).isoformat(),
        )
        await creds.import_identity(
            account_id=account_id,
            user=user_address,
            signer_private_key_hex=signer_key,
            role="follower",
            label="testnet-live-miniapp",
            owner_telegram_user_id=USER_TG_ID,
            owner_chat_id=USER_TG_ID,
            validation=validation,
        )
        await TelegramUserRepo(db).upsert(
            USER_TG_ID, USER_TG_ID, account_id=account_id, access_enabled=True
        )
        srepo = SettingsRepo(db)
        await srepo.upsert_policy(
            RiskPolicy(Decimal("0.01"), 20, Decimal("0.01"), enabled=True, allow_new_entries=False),
            account_id,
        )
        await srepo.set_flag("ready", "true")

        limiter, nonces = RateLimits(2400, 1200, 300), NonceStore(db)
        client = AsterClient(http, test_settings.rest_base_url, limiter, creds, creds, nonces)
        identity = creds.identity(account_id)
        flat_args = (http, test_settings.rest_base_url, identity, signer_key, nonces, limiter)
        await best_effort_flatten(*flat_args)
        runtime = LiveSignedRuntime(db, test_settings, creds, client, account_id)
        miniapp = TestClient(
            TestServer(
                create_miniapp_app(test_settings, UserApplicationService(runtime, admin_ids=[]))
            )
        )
        await miniapp.start_server()
        try:
            yield {
                "client": miniapp,
                "runtime": runtime,
                "db": db,
                "account_id": account_id,
                "auth": auth_headers(USER_TG_ID),
            }
        finally:
            await best_effort_flatten(*flat_args)
            await miniapp.close()


async def test_l7_pause_resume_via_real_miniapp_http(live_http_env):
    client: TestClient = live_http_env["client"]
    runtime: LiveSignedRuntime = live_http_env["runtime"]
    db: Database = live_http_env["db"]
    account_id: str = live_http_env["account_id"]
    auth = live_http_env["auth"]

    async def post(path: str, payload: dict | None = None, *, headers: dict | None = None):
        kw = {"headers": auth if headers is None else headers}
        if payload is not None:
            kw["json"] = payload
        return await client.post(path, **kw)

    bad_sig = await post(
        "/miniapp/api/session",
        headers={"X-Telegram-Init-Data": auth["X-Telegram-Init-Data"] + "x"},
    )
    assert bad_sig.status == 401

    unknown = await post(
        "/miniapp/api/session",
        headers={"X-Telegram-Init-Data": make_init_data(BOT_TOKEN, USER_TG_ID + 1)},
    )
    assert unknown.status == 200 and (await unknown.json())["access_state"] == "unknown"

    session = await post("/miniapp/api/session")
    assert session.status == 200
    sbody = await session.json()
    assert (
        sbody["connection_state"] == "connected" and sbody["copy_state"] == CopyState.PAUSED.value
    )

    dashboard = await post("/miniapp/api/dashboard", {"refresh": True})
    assert dashboard.status == 200, await dashboard.text()
    dbody = await dashboard.json()
    assert dbody["copy_state"] == CopyState.PAUSED.value
    assert dbody["snapshot_captured_at"] is not None and runtime.signed_reads >= 3

    missing = await post("/miniapp/api/resume", {})
    assert missing.status == 409 and (await missing.json())["error"] == "confirmation_expired"

    begin = await post("/miniapp/api/confirmation/begin", {"action": "resume"})
    assert begin.status == 200
    confirmation = await begin.json()
    assert confirmation["account_id"] == account_id

    stale = await post(
        "/miniapp/api/resume", {"confirmation": {**confirmation, "token": "not-the-issued-token"}}
    )
    assert stale.status == 409 and (await stale.json())["error"] == "confirmation_expired"

    resumed = await post("/miniapp/api/resume", {"confirmation": confirmation})
    assert resumed.status == 200, await resumed.text()
    assert (await resumed.json())["copy_state"] == CopyState.ACTIVE.value
    assert {"fresh_snapshot", "resume_safety_checked", "resumed", "reconciled"} <= set(
        runtime.actions
    )
    assert runtime.permission_reads >= 1
    policy = await SettingsRepo(db).get_policy(account_id)
    assert policy is not None and policy.allow_new_entries is True

    paused = await post("/miniapp/api/pause")
    assert paused.status == 200, await paused.text()
    assert (await paused.json())["copy_state"] == CopyState.PAUSED.value
    policy = await SettingsRepo(db).get_policy(account_id)
    assert policy is not None and policy.allow_new_entries is False


async def test_l8_real_diagnostic_snapshot(live_http_env):
    client: TestClient = live_http_env["client"]
    runtime: LiveSignedRuntime = live_http_env["runtime"]
    resp = await client.post(
        "/miniapp/api/dashboard", json={"refresh": True}, headers=live_http_env["auth"]
    )
    assert resp.status == 200, await resp.text()
    dashboard = await resp.json()
    assert dashboard["system_state"] == SystemState.READY.value
    assert dashboard["snapshot_captured_at"] is not None
    assert dashboard["open_positions"] == 0 and runtime.signed_reads >= 3
