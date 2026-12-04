"""Signed live acceptance gate for Stage 3 Part 2 read-only Activity."""

from __future__ import annotations

import asyncio
import time
from decimal import Decimal as D

import pytest
from aiohttp.test_utils import TestClient

from copytradeaster.app import App
from copytradeaster.application.models import RiskUpdateInput
from copytradeaster.application.service import UserApplicationService
from copytradeaster.aster.trading_api import AsterClient
from copytradeaster.domain.models import PosSide, Side
from copytradeaster.history.capture import HistoryCapture
from copytradeaster.history.reader import HistoryReader, Window
from copytradeaster.history.reconcile import HistoryReconciliationError
from copytradeaster.history.sync import HistorySynchronizer
from copytradeaster.storage.database import Database
from copytradeaster.storage.history import HistoryScope
from tests.testnet.support.app_live import arm_manual_master_admission
from tests.testnet.support.live_acceptance import SYMBOL, TEST_USER_ID, flatten, place
from tests.testnet.support.live_acceptance import live_app_stack as _live_app_stack
from tests.testnet.test_builder_engine_attribution_live import _open_master_with_stop, _order

pytestmark = pytest.mark.testnet

_FORBIDDEN_FIELDS = (
    "command_key",
    "client_order_id",
    "account_id",
    "payload",
    "address",
    "nonce",
    "private_key",
)
_FORBIDDEN_TEXT = (*_FORBIDDEN_FIELDS, "MARKET_OPEN", "PLACE_STOP", "MARKET_CLOSE", "RISK_CHANGED")
_SCOPED_PRE = (
    "user_activity_events",
    "follower_episode_allocations",
    "follower_episode_resolutions",
)
_SCOPED_POST = (
    "follower_episodes",
    "follower_episode_refs",
    "history_projection_boundaries",
    "history_capture_state",
    "history_scope_state",
    "history_sync_state",
    "history_order_checks",
    "follower_order_observations",
    "follower_cash_flows",
    "follower_fills",
)


async def _reset_activity_history(db: Database, account_id: str) -> None:
    params = (account_id, "testnet")
    for table in _SCOPED_PRE:
        await db.execute_write(f"DELETE FROM {table} WHERE account_id=? AND environment=?", params)
    await db.execute_write(
        "DELETE FROM follower_episode_aliases WHERE alias_ref IN "
        "(SELECT public_ref FROM follower_episode_refs WHERE account_id=? AND environment=?) "
        "OR target_ref IN "
        "(SELECT public_ref FROM follower_episode_refs WHERE account_id=? AND environment=?)",
        (*params, *params),
    )
    for table in _SCOPED_POST:
        await db.execute_write(f"DELETE FROM {table} WHERE account_id=? AND environment=?", params)
    for table in ("order_links", "execution_commands"):
        await db.execute_write(f"DELETE FROM {table} WHERE account_id=?", (account_id,))


async def _capture_until(
    app: App, client: AsterClient, *, start_ms: int, wanted: set[str], timeout_s: float = 30.0
) -> None:
    scope = HistoryScope("copyc1", "testnet")
    capture = HistoryCapture(
        app.history, app.episodes, events=app.user_events, commands=app.commands
    )
    synchronizer = HistorySynchronizer(HistoryReader(client), app.history)
    deadline, last_kinds, last_error = time.monotonic() + timeout_s, set(), None
    while time.monotonic() < deadline:
        try:
            await capture.capture_and_publish(
                scope,
                SYMBOL,
                Window(start_ms, int(time.time() * 1000)),
                snapshots=client,
                synchronizer=synchronizer,
                notify_eligible=True,
            )
            last_error = None
        except HistoryReconciliationError as exc:
            last_error = exc
        last_kinds = {row.event.kind for row in await app.user_events.list_owned(scope, limit=100)}
        if wanted <= last_kinds:
            return
        await asyncio.sleep(2)
    raise AssertionError(
        f"history capture did not publish {sorted(wanted)}; "
        f"seen={sorted(last_kinds)} last_error={last_error}"
    )


def _assert_safe_items(items: list[dict]) -> None:
    for item in items:
        for forbidden in _FORBIDDEN_FIELDS:
            assert forbidden not in item
        assert item["status"] in {"completed", "pending", "failed"}
        assert item["category"] in {"trade", "system"}


@pytest.fixture
async def live_app_stack(tmp_path):
    async with _live_app_stack(
        tmp_path, name="live-activity", clear_basis=False, arm_admission=False
    ) as stack:
        await _reset_activity_history(stack["db"], "copyc1")
        await arm_manual_master_admission(stack["app"], stack["client"])
        yield stack


async def test_live_production_activity_acceptance_gate(live_app_stack):
    app: App = live_app_stack["app"]
    application: UserApplicationService = live_app_stack["application"]
    client: AsterClient = live_app_stack["client"]
    http_client: TestClient = live_app_stack["http_client"]
    hedge_master = live_app_stack["hedge_master"]
    headers = {"X-Dev-User-Id": str(TEST_USER_ID), "Content-Type": "application/json"}

    async def post_activity(flt: str) -> dict:
        resp = await http_client.post(
            "/miniapp/api/activity", headers=headers, json={"filter": flt, "page": 0}
        )
        assert resp.status == 200
        return await resp.json()

    data0 = await post_activity("all")
    assert data0["filter"] == "all" and data0["page"] == 0 and isinstance(data0["items"], list)
    _assert_safe_items(data0["items"])

    order_qty, pos_side = D("0.002"), (PosSide.LONG if hedge_master else PosSide.BOTH)
    ts = int(time.time() * 1000)
    capture_start = ts - 5_000
    await _open_master_with_stop(
        client, hedge_master, order_qty, f"live-act-m-open-{ts}", f"live-act-m-stop-{ts}"
    )
    await app.projector.rebuild_full(client, "main")
    await app.reconcile_follower("copyc1", reason="test_live_activity_open")
    await _capture_until(
        app, client, start_ms=capture_start, wanted={"POSITION_OPENED", "PROTECTION_SET"}
    )

    updated_risk = await application.update_risk(
        TEST_USER_ID, RiskUpdateInput(risk_percent=D("0.02"))
    )
    assert updated_risk.risk_percent == D("0.02")

    items = (await post_activity("all"))["items"]
    assert items, "expected user events after the open + stop cycle"
    titles = [item["title"] for item in items]
    assert any(t.startswith("Открыта BTCUSDT") for t in titles), titles
    assert any(t.startswith("Стоп BTCUSDT установлен") for t in titles), titles
    assert any(t.startswith("Риск на сделку") for t in titles), titles

    trade_data = await post_activity("trade")
    assert trade_data["filter"] == "trade" and trade_data["items"]
    assert all(i["category"] == "trade" and i["symbol"] == SYMBOL for i in trade_data["items"])
    trade_titles = [i["title"] for i in trade_data["items"]]
    assert any(t.startswith("Открыта BTCUSDT") for t in trade_titles)
    assert any(t.startswith("Стоп BTCUSDT установлен") for t in trade_titles)

    sys_data = await post_activity("system")
    assert sys_data["filter"] == "system" and sys_data["items"]
    assert all(
        i["category"] == "system"
        and i["symbol"] is None
        and i["status"] in {"completed", "pending", "failed"}
        for i in sys_data["items"]
    )
    sys_titles = [i["title"] for i in sys_data["items"]]
    assert any(t.startswith("Риск на сделку") for t in sys_titles), sys_titles
    assert not (set(trade_titles) & set(sys_titles)), "categories must partition the journal"

    for item in items:
        assert item["status"] in {"completed", "pending", "failed"} and item["remediation"] is None
        for forbidden in _FORBIDDEN_TEXT:
            assert forbidden not in (item["title"] or "")
            assert forbidden not in (item.get("remediation") or "")

    await place(
        client,
        "main",
        _order(
            Side.SELL,
            "MARKET",
            order_qty,
            f"live-act-m-close-{ts}",
            position_side=pos_side,
            reduce_only=not hedge_master,
        ),
    )
    await app.projector.rebuild_full(client, "main")
    await app.reconcile_follower("copyc1", reason="test_live_activity_close")
    await _capture_until(app, client, start_ms=capture_start, wanted={"POSITION_CLOSED"})

    closed_titles = [i["title"] for i in (await post_activity("trade"))["items"]]
    assert any(t.startswith("Закрыта BTCUSDT") for t in closed_titles), closed_titles

    await flatten(client, "main", hedge_master, "final-m")
    await flatten(client, "copyc1", live_app_stack["hedge_follower"], "final-f")
    _assert_safe_items((await post_activity("all"))["items"])
