"""Signed testnet e2e: Mini App part-1 Builder onboarding and verification trade."""

from __future__ import annotations

import asyncio
import secrets
from decimal import Decimal as D

import httpx
import pytest

from copytradeaster.application.adapters import SqliteOnboardingStore
from copytradeaster.aster.rate_limits import RateLimits
from copytradeaster.aster.signing import prepare_signed_request
from copytradeaster.aster.trading_api import AsterClient
from copytradeaster.config import Settings
from copytradeaster.credentials.service import SqliteCredentials
from copytradeaster.domain.models import TradingIdentity
from copytradeaster.onboarding.builder import BuilderOnboardingService
from copytradeaster.onboarding.errors import OnboardingError
from copytradeaster.onboarding.models import (
    BuilderOnboardingConfig,
    BuilderPrepareRequest,
    OnboardingCommit,
)
from copytradeaster.storage.database import Database
from copytradeaster.storage.repositories import NonceStore, TelegramUserRepo
from tests.testnet.support.builder_live import (
    best_effort_flatten,
    ensure_testnet_guard,
    load_wallet_section,
    signed_read_json,
)
from tests.testnet.support.live_acceptance import SYMBOL
from tests.testnet.test_builder_onboarding_recovery_live import _submit_with_read_retries
from tests.testnet.test_live_account_builder_acceptance import _sign_eip712

pytestmark = pytest.mark.testnet

QTY = D("0.002")
FEE_RATE = "0.0001"
USER_SECTION = "copyc2"
BUILDER_SECTION = "builder"
USER_TG_ID = 777_000_001
_MODULE: dict = {}


class _RecordingStore:
    def __init__(self, db: Database) -> None:
        self._inner = SqliteOnboardingStore(db, SqliteCredentials(db, bytes.fromhex("11" * 32)))
        self.commits: list[OnboardingCommit] = []

    async def find_identity_conflict(self, telegram_user_id: int, user_address: str):
        return await self._inner.find_identity_conflict(telegram_user_id, user_address)

    async def commit_onboarding(self, commit: OnboardingCommit) -> None:
        self.commits.append(commit)
        await self._inner.commit_onboarding(commit)

    def __getattr__(self, name: str):
        return getattr(self._inner, name)


@pytest.fixture(scope="module")
def settings(tmp_path_factory):
    cfg = Settings(
        db_path=tmp_path_factory.mktemp("builder-e2e") / "builder-e2e.sqlite3",
        log_path=tmp_path_factory.mktemp("builder-e2e-logs") / "builder.log",
        builder_name="copytradeaster",
        max_fee_rate=FEE_RATE,
    )
    ensure_testnet_guard(cfg.rest_base_url, 714, cfg.registration_chain_id)
    return cfg


@pytest.fixture
async def http(settings):
    async with httpx.AsyncClient(timeout=httpx.Timeout(20.0)) as client:
        yield client


@pytest.fixture
async def flowctx(settings, http):
    if "commit" not in _MODULE:
        async with Database(settings.db_path) as db:
            await db.migrate()
            await TelegramUserRepo(db).upsert(USER_TG_ID, USER_TG_ID)
            limiter = RateLimits(
                settings.weight_limit_per_min,
                settings.orders_limit_per_min,
                settings.orders_limit_per_10s,
            )
            store = _RecordingStore(db)
            user_address, user_key = load_wallet_section(USER_SECTION)
            builder_address, builder_key = load_wallet_section(BUILDER_SECTION)
            cfg = BuilderOnboardingConfig.from_profile(
                settings.network_profile,
                builder_address=builder_address,
                builder_name=settings.builder_name,
                max_fee_rate=settings.max_fee_rate,
                agent_expiry_days=settings.builder_agent_expiry_days,
                approval_ttl_s=settings.builder_approval_ttl_s,
                require_agent_ip_whitelist=False,
                expected_position_mode=settings.position_mode,
            )

            def factory(ids, keys):
                return AsterClient(
                    http, settings.rest_base_url, limiter, ids, keys, NonceStore(db), dry_run=False
                )

            service = BuilderOnboardingService(http, limiter, factory, store, config=cfg)
            prepared = await service.prepare(BuilderPrepareRequest(USER_TG_ID, user_address))
            signature = _sign_eip712(prepared.eip712, user_key)
            try:
                result = await _submit_with_read_retries(
                    service, USER_TG_ID, prepared.pending_id, signature
                )
            except OnboardingError as exc:
                if exc.code.value == "agent_submit_failed":
                    pytest.skip(
                        "builder address is not registered in Aster; register it "
                        "via the web Builder Center and rerun this e2e"
                    )
                pytest.fail(f"builder onboarding failed on testnet: {exc.code.value}")
            assert result.paused is True and store.commits, "commit was not captured"
            _MODULE.update(
                {
                    "result": result,
                    "commit": store.commits[0],
                    "user_address": user_address,
                    "user_key": user_key,
                    "builder_address": builder_address,
                    "builder_key": builder_key,
                    "limiter": limiter,
                    "settings": settings,
                }
            )

    async with Database(settings.db_path) as db:
        _MODULE["db"] = db
        yield _MODULE


def _coid(label: str) -> str:
    return f"ctE2E{label}{secrets.token_hex(6)}"


class _SignerApi:
    def __init__(self, ctx: dict, http: httpx.AsyncClient) -> None:
        commit: OnboardingCommit = ctx["commit"]
        self.http = http
        self.base_url: str = ctx["settings"].rest_base_url
        self.identity = TradingIdentity(
            commit.account_id, commit.user_address, commit.signer_address, chain_id=714
        )
        self.key: str = commit.signer_private_key
        self.nonces = NonceStore(ctx["db"])
        self.limiter: RateLimits = ctx["limiter"]
        self.builder: str = ctx["builder_address"]

    async def read(self, path: str, params: dict[str, str], *, weight: int, **kw):
        return await signed_read_json(
            self.http,
            self.base_url,
            path,
            params,
            self.identity,
            self.key,
            self.nonces,
            self.limiter,
            weight=weight,
            **kw,
        )

    async def signed_post(
        self, path: str, params: dict[str, str], *, is_order: bool = False
    ) -> httpx.Response:
        await self.limiter.acquire_request(1)
        if is_order:
            await self.limiter.acquire_order("builder-e2e")
        nonce = await self.nonces.next_nonce(self.identity.signer)
        _, full = prepare_signed_request(params, self.identity, self.key, nonce)
        return await self.http.post(f"{self.base_url}{path}?{full}", content=b"")

    async def write(self, path: str, params: dict[str, str], *, is_order: bool = False) -> dict:
        resp = await self.signed_post(path, params, is_order=is_order)
        try:
            body = resp.json()
        except ValueError:
            pytest.fail(f"signed POST {path} returned non-JSON HTTP {resp.status_code}")
        if not isinstance(body, dict):
            pytest.fail(f"signed POST {path} returned a non-object payload")
        code = int(body.get("code", 0) or 0)
        if resp.status_code >= 400 or code < 0:
            pytest.fail(f"signed POST {path} was rejected (http={resp.status_code}, code={code})")
        return body

    async def place_order_resolved(self, params: dict[str, str], *, label: str) -> dict:
        coid = _coid(label)
        unknown = False
        try:
            resp = await self.signed_post(
                "/fapi/v3/order", {**params, "newClientOrderId": coid}, is_order=True
            )
        except httpx.TransportError:
            unknown = True
        else:
            try:
                parsed = resp.json()
            except ValueError:
                parsed = None
            body = parsed if isinstance(parsed, dict) else {}
            code = int(body.get("code", 0) or 0)
            if resp.status_code < 400 and code >= 0 and body:
                return body
            unknown = resp.status_code >= 500 or code in {-1000, -1006, -1007}
            if not unknown:
                pytest.fail(f"order {label} was rejected (http={resp.status_code}, code={code})")
        assert unknown
        for attempt in range(6):
            found = await self.read(
                "/fapi/v3/order",
                {"symbol": SYMBOL, "origClientOrderId": coid},
                weight=1,
                allowed_error_codes=frozenset({-2013}),
            )
            if isinstance(found, dict):
                return found
            if attempt < 5:
                await asyncio.sleep(0.75)
        pytest.fail(f"order {label} outcome remained unknown after query resolution")

    async def is_hedge(self) -> bool:
        dual = await self.read("/fapi/v3/positionSide/dual", {}, weight=30)
        assert isinstance(dual, dict)
        return bool(dual.get("dualSidePosition"))

    async def assert_flat(self, msg: str, *, check_orders: bool = True) -> None:
        positions = await self.read("/fapi/v3/positionRisk", {"symbol": SYMBOL}, weight=5)
        assert isinstance(positions, list)
        amounts = [D(str(p.get("positionAmt", "0"))) for p in positions] or [D(0)]
        assert all(amount == 0 for amount in amounts), f"{msg}: {positions}"
        if check_orders:
            assert await self.read("/fapi/v3/openOrders", {"symbol": SYMBOL}, weight=1) == []

    async def flatten(self) -> None:
        await best_effort_flatten(
            self.http, self.base_url, self.identity, self.key, self.nonces, self.limiter, SYMBOL
        )


async def test_agent_committed_paused_with_builder_fields(flowctx):
    result, commit = flowctx["result"], flowctx["commit"]
    assert result.paused is True and result.account_masked.startswith("0x")
    assert result.builder_name == "copytradeaster" and result.max_fee_rate == FEE_RATE
    assert commit.allow_new_entries is False
    assert commit.validation.can_perp_trade is True and commit.validation.can_withdraw is False


async def test_builder_order_with_fee_rate_round_trip(flowctx, http):
    api = _SignerApi(flowctx, http)
    await api.write("/fapi/v3/leverage", {"symbol": SYMBOL, "leverage": "20"})
    hedge = await api.is_hedge()
    base = {
        "symbol": SYMBOL,
        "type": "MARKET",
        "quantity": str(QTY),
        "builder": api.builder,
        "feeRate": FEE_RATE,
    }
    order_id = None
    try:
        opened = await api.place_order_resolved(
            {**base, "side": "BUY", **({"positionSide": "LONG"} if hedge else {})},
            label="CapOpen",
        )
        order_id = opened.get("orderId") or opened.get("i")
        assert order_id, opened
        close_mode = {"positionSide": "LONG"} if hedge else {"reduceOnly": "true"}
        closed = await api.place_order_resolved(
            {**base, "side": "SELL", **close_mode}, label="CapClose"
        )
        assert closed.get("orderId"), closed
        await api.assert_flat("positions should be flat after round trip")
    finally:
        await api.flatten()

    assert order_id is not None
    b_ident = TradingIdentity(
        "builder", flowctx["builder_address"], flowctx["builder_address"], chain_id=714
    )
    body = await signed_read_json(
        http,
        api.base_url,
        "/fapi/v3/builder/userTrades",
        {"symbol": SYMBOL},
        b_ident,
        flowctx["builder_key"],
        api.nonces,
        api.limiter,
        weight=5,
        allowed_error_codes=frozenset({-2015, -2016}),
        optional_after_retries=True,
    )
    if body is None:
        print(
            "WARNING: /builder/userTrades is not queryable with a bare builder "
            "identity (no agent) — fee statement check deferred to part 2"
        )
    else:
        assert isinstance(body, (dict, list))
        rows = body if isinstance(body, list) else body.get("rows", [])
        ours = [r for r in rows if str(r.get("orderId", "")) == str(order_id)]
        assert ours, f"builder userTrades missing order {order_id}: {body}"
        assert all("builderFee" in r for r in ours), ours


async def test_exchange_rejects_fee_rate_above_approved_cap(flowctx, http):
    api = _SignerApi(flowctx, http)
    hedge = await api.is_hedge()
    await api.assert_flat("account should be flat before test", check_orders=False)
    params = {
        "symbol": SYMBOL,
        "side": "BUY",
        "type": "MARKET",
        "quantity": str(QTY),
        "builder": api.builder,
        "feeRate": "0.0005",
        "newClientOrderId": _coid("AboveCap"),
        **({"positionSide": "LONG"} if hedge else {}),
    }
    try:
        resp = await api.signed_post("/fapi/v3/order", params, is_order=True)
        body = resp.json()
        assert isinstance(body, dict)
        assert resp.status_code >= 400 or int(body.get("code", 0)) < 0, (
            f"unexpected above-cap order acceptance: {body}"
        )
        msg = str(body.get("msg", "")).casefold()
        assert "fee" in msg and any(
            t in msg for t in ("max", "limit", "cap", "exceed", "approved")
        ), f"exchange rejection did not identify the approved fee cap: {body}"
        await api.assert_flat("positions should remain flat after rejected order")
    finally:
        await api.flatten()
