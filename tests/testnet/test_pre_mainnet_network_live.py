"""Package C: network-profile + unified preflight live matrix (marker `testnet`)."""

from __future__ import annotations

import contextlib
import os
import time
from pathlib import Path
from typing import Any

import httpx
import pytest

from copytradeaster.app import App, now_ms
from copytradeaster.aster.network_profile import AsterNetworkProfile
from copytradeaster.aster.rate_limits import RateLimits
from copytradeaster.aster.trading_api import AsterClient, AsterError, PlaceOrderRequest
from copytradeaster.config import Settings
from copytradeaster.credentials.service import SqliteCredentials
from copytradeaster.domain.models import Side
from copytradeaster.onboarding.models import BuilderOnboardingConfig, DirectOnboardingConfig
from copytradeaster.onboarding.preflight import run_mainnet_preflight
from copytradeaster.storage.database import Database
from copytradeaster.storage.repositories import CommandRepo, NonceStore
from tests.testnet.support import live_matrix as _lm

pytestmark = [
    pytest.mark.testnet,
    pytest.mark.skipif(
        os.environ.get("CT_TESTNET") != "1", reason="signed testnet runs require CT_TESTNET=1"
    ),
]

MAINNET_REST = "https://fapi.asterdex.com"
MAINNET_WS = "wss://fstream.asterdex.com/ws"


def _mainnet_settings_for(tmp_path: Path, name: str) -> Settings:
    settings = Settings(
        db_path=tmp_path / f"{name}.sqlite3",
        log_path=tmp_path / f"{name}.log",
        rest_base_url=MAINNET_REST,
        ws_user_base=MAINNET_WS,
        trading_chain_id=1666,
        allow_mainnet=True,
        testnet_ip_whitelist_override=False,
    )
    if settings.dry_run:
        pytest.fail("live matrix refuses to run in dry_run: orders would be fake")
    return settings


async def _testnet_client(
    settings: Settings, db: Database
) -> tuple[AsterClient, httpx.AsyncClient, SqliteCredentials]:
    creds = SqliteCredentials(db, settings.encryption_key_bytes())
    await creds.load()
    if "main" not in creds.account_ids():
        pytest.skip("main account credentials are required for the flat audit")
    http = httpx.AsyncClient(timeout=httpx.Timeout(15.0))
    limiter = RateLimits(
        settings.weight_limit_per_min, settings.orders_limit_per_min, settings.orders_limit_per_10s
    )
    return (
        AsterClient(http, settings.rest_base_url, limiter, creds, creds, NonceStore(db)),
        http,
        creds,
    )


async def _flatten_and_audit(settings: Settings) -> None:
    db = Database(settings.db_path)
    await db.connect()
    http: httpx.AsyncClient | None = None
    try:
        client, http, _ = await _testnet_client(settings, db)
        try:
            for order in await client.open_orders("main"):
                with contextlib.suppress(Exception):
                    await client.cancel_order(
                        "main", order.symbol, orig_client_order_id=order.client_order_id
                    )
            for position in await client.position_risk("main"):
                if position.position_amt != 0:
                    with contextlib.suppress(Exception):
                        await client.place_order(
                            "main",
                            PlaceOrderRequest(
                                symbol=position.symbol,
                                side=Side.SELL if position.position_amt > 0 else Side.BUY,
                                type="MARKET",
                                quantity=abs(position.position_amt),
                                reduce_only=position.position_side.value == "BOTH",
                                position_side=position.position_side,
                                new_client_order_id=f"pm-flat-{int(time.time() * 1000)}",
                                new_order_resp_type="RESULT",
                            ),
                        )
        finally:
            nonzero = [p for p in await client.position_risk("main") if p.position_amt != 0]
            if nonzero:
                pytest.fail(f"flat audit failed: {len(nonzero)} open position leg(s)")
            orders = await client.open_orders("main")
            if orders:
                pytest.fail(f"flat audit failed: {len(orders)} open order(s)")
    finally:
        if http is not None:
            with contextlib.suppress(Exception):
                await http.aclose()
        await db.close()


class _ModeFailingReads:
    def __init__(self, inner: AsterClient) -> None:
        self._inner = inner

    def __getattr__(self, name: str) -> Any:
        return getattr(self._inner, name)

    async def get_position_mode(self, account_id: str) -> bool:
        raise AsterError(-1006, "injected mode-metadata outage", None)


async def test_mainnet_profile_app_composition_no_orders(tmp_path: Path) -> None:
    settings, _ = await _lm.prepare_scratch(tmp_path, "pm-c-network")
    mainnet = _mainnet_settings_for(tmp_path, "pm-c-network-mainnet").model_copy(
        update={"db_path": settings.db_path}
    )
    app = App(mainnet)
    try:
        profile = mainnet.network_profile
        assert profile == AsterNetworkProfile.mainnet()
        assert profile.is_mainnet and not profile.is_testnet
        assert profile.rest_base_url == MAINNET_REST
        assert profile.ws_user_base == MAINNET_WS
        assert profile.trading_chain_id == 1666 and profile.registration_chain_id == 56
        assert app.cfg.rest_base_url == profile.rest_base_url
        assert app.cfg.ws_user_base == profile.ws_user_base
        assert app.cfg.trading_chain_id == profile.trading_chain_id
        assert app.cfg.network_profile == profile
        await app.db.connect()
        await app.credentials.load()
        for account_id in app.credentials.account_ids():
            assert app.credentials.identity(account_id).chain_id == 1666
        direct = DirectOnboardingConfig.from_profile(profile)
        builder = BuilderOnboardingConfig.from_profile(
            profile, builder_address="0x2576e9E40A9280721CC15c57BA2F2E1C1c536EF8"
        )
        assert direct.base_url == MAINNET_REST and direct.trading_chain_id == 1666
        assert builder.base_url == MAINNET_REST and builder.trading_chain_id == 1666
        assert builder.registration_chain_id == 56
        for bad in (
            (MAINNET_REST, MAINNET_WS, 714),
            ("https://fapi.asterdex-testnet.com", "wss://fstream.asterdex-testnet.com/ws", 1666),
            ("https://localhost:8443", "wss://localhost:8443/ws", 714),
            (
                "https://fapi.asterdex.com.evil.example",
                "wss://fstream.asterdex.com.evil.example/ws",
                1666,
            ),
        ):
            with pytest.raises(ValueError):
                AsterNetworkProfile.resolve(*bad)
    finally:
        with contextlib.suppress(Exception):
            await app.stop()
        await _flatten_and_audit(settings)


async def test_preflight_blocks_on_forced_mode_metadata_failure(tmp_path: Path) -> None:
    settings, _ = await _lm.prepare_scratch(tmp_path, "pm-c-preflight-mode")
    mainnet = _mainnet_settings_for(tmp_path, "pm-c-preflight-mode-mainnet")
    profile = mainnet.network_profile
    assert profile.is_mainnet
    db = Database(settings.db_path)
    await db.connect()
    http: httpx.AsyncClient | None = None
    try:
        client, http, creds = await _testnet_client(settings, db)
        identity = creds.identity("main")
        reads: Any = _ModeFailingReads(client)
        agent_cfg = DirectOnboardingConfig(
            base_url=settings.rest_base_url, trading_chain_id=714, require_agent_ip_whitelist=False
        )
        report = await run_mainnet_preflight(
            profile=profile,
            settings=mainnet,
            reads=reads,
            commands=CommandRepo(db),
            account_id="main",
            expected_signer_address=identity.signer,
            user_address=identity.user,
            agent_config=agent_cfg,
            now_ms=now_ms,
        )
        assert report.blocked and "position_mode" in report.blocked_names()
    finally:
        if http is not None:
            with contextlib.suppress(Exception):
                await http.aclose()
        await db.close()
        await _flatten_and_audit(settings)


async def test_preflight_blocks_on_seeded_in_flight_row(tmp_path: Path) -> None:
    settings, _ = await _lm.prepare_scratch(tmp_path, "pm-c-preflight-inflight")
    db = Database(settings.db_path)
    await db.connect()
    http: httpx.AsyncClient | None = None
    try:
        client, http, creds = await _testnet_client(settings, db)
        identity = creds.identity("main")
        commands = CommandRepo(db)
        await commands.insert(
            command_key="pm-c-seeded-inflight",
            account_id="main",
            trade_id=None,
            kind="OPEN",
            payload_json="{}",
            priority=1,
            client_order_id="pm-c-seeded-inflight",
        )
        await commands.set_status("pm-c-seeded-inflight", "SENDING")
        try:
            reads: Any = client
            agent_cfg = DirectOnboardingConfig(
                base_url=settings.rest_base_url,
                trading_chain_id=714,
                require_agent_ip_whitelist=False,
            )
            report = await run_mainnet_preflight(
                profile=settings.network_profile,
                settings=settings,
                reads=reads,
                commands=commands,
                account_id="main",
                expected_signer_address=identity.signer,
                user_address=identity.user,
                agent_config=agent_cfg,
                now_ms=now_ms,
            )
            assert report.blocked and "no_inflight" in report.blocked_names()
        finally:
            with contextlib.suppress(Exception):
                await commands.set_status("pm-c-seeded-inflight", "FAILED", "seed cleanup")
    finally:
        if http is not None:
            with contextlib.suppress(Exception):
                await http.aclose()
        await db.close()
        await _flatten_and_audit(settings)
