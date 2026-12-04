from __future__ import annotations

import asyncio
import hashlib
import hmac
import json
import time
from collections.abc import AsyncIterator, Callable
from contextlib import asynccontextmanager
from decimal import Decimal
from types import SimpleNamespace
from typing import Any
from urllib.parse import urlencode

import pytest
from aiohttp import WSMsgType
from aiohttp.test_utils import TestClient, TestServer

from copytradeaster.application.models import (
    RiskDTO,
    RiskUpdateInput,
    TradeEventsPage,
    ValidationError,
)
from copytradeaster.config import Settings
from copytradeaster.miniapp.live import MiniAppLiveHub, MiniAppLiveRuntime
from copytradeaster.miniapp.server import create_miniapp_app
from copytradeaster.miniapp.transport import RateLimitConfig
from tests.conftest import auth_headers, make_settings
from tests.support.fakes import FakeApplication


class MiniAppFake(FakeApplication):
    def __init__(self, **ov: Any) -> None:
        super().__init__(reject_admin_confirmations=True, **ov)
        self.dashboard_refresh_calls: list[tuple[int, bool]] = []
        self.positions_refresh_calls: list[tuple[int, bool]] = []
        self.status_calls: list[tuple[int, bool]] = []
        self.trade_events_page: TradeEventsPage | None = None

    async def dashboard(self, uid: int, refresh: bool = False) -> Any:
        self.dashboard_refresh_calls.append((uid, refresh))
        return await self._run_op("dashboard", uid)

    async def positions(self, uid: int, refresh: bool = False) -> Any:
        self.positions_refresh_calls.append((uid, refresh))
        return await self._run_op("positions", uid)

    async def status(self, uid: int, refresh: bool = False) -> Any:
        self.status_calls.append((uid, refresh))
        return await super().status(uid, refresh=refresh)

    async def update_risk(self, uid: int, values: Any) -> RiskDTO:
        self.updated_risk.append(values)
        self._check()
        if not isinstance(values, RiskUpdateInput) or values.risk_percent is None:
            raise ValidationError("risk values are invalid")
        self.risk_dto = RiskDTO(Decimal(str(values.risk_percent)))
        return self.risk_dto

    async def trade_events(self, uid: int, trade_ref: str, **kw: Any) -> Any:
        if self.trade_events_page is None:
            return await self._run_op("trade_events", uid, trade_ref, **kw)
        self.history_calls.append(("trade_events", uid, trade_ref, kw))
        self._check()
        return self.trade_events_page


@asynccontextmanager
async def miniapp_client(
    settings: Settings | None = None,
    app_double: Any = None,
    live: Any = None,
    *,
    rate_limits: RateLimitConfig | None = None,
) -> AsyncIterator[TestClient]:
    app = create_miniapp_app(
        settings or make_settings(),
        app_double if app_double is not None else MiniAppFake(),
        live,
        rate_limits=rate_limits,
    )
    client = TestClient(TestServer(app))
    await client.start_server()
    try:
        yield client
    finally:
        await client.close()


@pytest.fixture
def fake_app() -> MiniAppFake:
    return MiniAppFake()


@pytest.fixture
async def client(fake_app: MiniAppFake) -> AsyncIterator[TestClient]:
    async with miniapp_client(app_double=fake_app) as test_client:
        yield test_client


async def post_json(
    client: TestClient,
    path: str,
    payload: Any = None,
    *,
    user_id: int | None = 777,
    headers: dict[str, str] | None = None,
) -> tuple[int, Any]:
    url = path if path.startswith("/") else f"/miniapp/api/{path}"
    hdrs = (
        headers if headers is not None else (auth_headers(user_id) if user_id is not None else None)
    )
    kw: dict[str, Any] = {}
    if payload is not None:
        kw["json"] = payload
    if hdrs is not None:
        kw["headers"] = hdrs
    resp = await client.post(url, **kw)
    return resp.status, await resp.json()


def make_custom_init_data(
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
    check = "\n".join(f"{k}={v}" for k, v in sorted(pairs.items()))
    sig = hmac.new(
        hmac.new(b"WebAppData", token.encode(), hashlib.sha256).digest(),
        check.encode(),
        hashlib.sha256,
    ).hexdigest()
    return urlencode([*pairs.items(), ("hash", sig), *(extra_pairs or ())])


async def ws_auth(
    client: TestClient, ticket: str, *, headers: dict[str, str] | None = None
) -> tuple[Any, dict[str, Any]]:
    ws = await client.ws_connect("/miniapp/api/live", headers=headers)
    await ws.send_json({"type": "auth", "ticket": ticket})
    return ws, await ws.receive_json(timeout=2.0)


async def assert_ws_closed(ws: Any, expected_code: int) -> None:
    msg = await ws.receive(timeout=2.0)
    assert msg.type in {WSMsgType.CLOSE, WSMsgType.CLOSED} and ws.close_code == expected_code


def make_live_runtime(
    *,
    whitelist: list[str] | None = None,
    apply_mark_prices: Callable[[dict[str, Decimal]], Any] | None = None,
    mark_prices: Any = None,
    private_health: dict[str, bool] | None = None,
    market_frames: dict[str, float] | None = None,
    quotes_live: bool = False,
    hub: MiniAppLiveHub | None = None,
    ws_factory: Any = None,
    coordinator: Any = None,
    registry: Any = None,
) -> MiniAppLiveRuntime:
    live = object.__new__(MiniAppLiveRuntime)
    live._stop, live._fallback_quotes_at, live._quotes_live = asyncio.Event(), {}, quotes_live
    live._market_frames = {} if market_frames is None else market_frames
    live._private_health = {} if private_health is None else private_health
    live.hub = hub if hub is not None else MiniAppLiveHub()
    app_ns: dict[str, Any] = {
        "cfg": SimpleNamespace(
            ws_user_base="wss://example.invalid/ws",
            listenkey_keepalive_min=50,
            symbol_whitelist=whitelist if whitelist is not None else ["BTCUSDT"],
        ),
        "follower_snapshots": SimpleNamespace(
            apply_mark_prices=apply_mark_prices or (lambda _p: None)
        ),
    }
    if mark_prices is not None:
        app_ns["master_client"] = SimpleNamespace(mark_prices=mark_prices)
    if coordinator is not None:
        app_ns["coordinator"] = coordinator
    if registry is not None:
        app_ns["follower_registry"] = registry
    live.app = SimpleNamespace(**app_ns)
    if ws_factory is not None:
        live._market_ws_factory = ws_factory
    return live
