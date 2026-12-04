"""Signed live acceptance gate for Stage 3 Part 2 Notifications."""

from __future__ import annotations

import asyncio
import contextlib
import time
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from decimal import Decimal as D
from pathlib import Path

import pytest
from aiogram import Bot
from aiohttp.test_utils import TestClient

from copytradeaster.app import App
from copytradeaster.aster.trading_api import AsterClient
from copytradeaster.domain.models import PosSide, Side
from copytradeaster.notifications.worker import TelegramOutboxWorker
from copytradeaster.storage.database import Database
from copytradeaster.storage.repositories import TelegramUserRepo
from tests.testnet.support.live_acceptance import SYMBOL, flatten, place
from tests.testnet.support.live_acceptance import live_app_stack as _live_app_stack
from tests.testnet.test_builder_engine_attribution_live import _open_master_with_stop, _order

pytestmark = pytest.mark.testnet

TEST_USER_ID = 8264892202
FOLLOWER_ACCOUNT = "tg-8264892202"


async def _user_outbox_rows(db: Database, after_id: int = 0) -> list[dict]:
    rows = await db.fetchall(
        "SELECT id, telegram_user_id, chat_id, status, kind, text FROM notification_outbox "
        "WHERE telegram_user_id=? AND id>? ORDER BY id",
        (TEST_USER_ID, after_id),
    )
    return [dict(row) for row in rows]


@asynccontextmanager
async def _notif_stack(
    tmp_path: Path, name: str, *, with_worker: bool = True
) -> AsyncIterator[dict]:
    async with _live_app_stack(
        tmp_path,
        name=name,
        follower=FOLLOWER_ACCOUNT,
        telegram_user_id=TEST_USER_ID,
        require_bot_token=True,
        require_existing_owner=True,
        with_notifier=True,
        composition="stage2",
        clear_journal=True,
        clear_basis=False,
    ) as stack:
        app, users = stack["app"], stack["users"]
        owner_row = await users.by_account(FOLLOWER_ACCOUNT)
        assert owner_row is not None
        original_enabled = bool(owner_row["notifications_enabled"])
        bot = Bot(stack["settings"].telegram_token_value()) if with_worker else None
        worker = (
            TelegramOutboxWorker(
                bot=bot,
                db=app.db,
                concurrency=1,
                poll_interval=0.2,
                per_chat_interval=0.0,
                max_attempts=3,
            )
            if bot is not None
            else None
        )
        baseline_leverage = app.leverage.confirmed(FOLLOWER_ACCOUNT, SYMBOL)
        outbox_row = await app.db.fetchone(
            "SELECT COALESCE(MAX(id), 0) AS max_id FROM notification_outbox"
        )
        try:
            yield {
                **stack,
                "worker": worker,
                "original_enabled": original_enabled,
                "outbox_baseline_max": int(outbox_row["max_id"]),
            }
        finally:
            await users.set_notifications_enabled(TEST_USER_ID, original_enabled)
            if baseline_leverage is not None:
                with contextlib.suppress(Exception):
                    await app.master_client.set_leverage(
                        FOLLOWER_ACCOUNT, SYMBOL, int(baseline_leverage)
                    )
            if bot is not None:
                with contextlib.suppress(Exception):
                    await bot.session.close()


@pytest.fixture
async def live_app_stack(tmp_path):
    async with _notif_stack(tmp_path, "live-notifications") as stack:
        yield stack


async def test_live_production_notifications_acceptance_gate(live_app_stack):
    app: App = live_app_stack["app"]
    client: AsterClient = live_app_stack["client"]
    http_client: TestClient = live_app_stack["http_client"]
    worker: TelegramOutboxWorker = live_app_stack["worker"]
    users: TelegramUserRepo = live_app_stack["users"]
    baseline_max: int = live_app_stack["outbox_baseline_max"]
    hedge_master = live_app_stack["hedge_master"]
    headers = {"X-Dev-User-Id": str(TEST_USER_ID), "Content-Type": "application/json"}
    pos_side = PosSide.LONG if hedge_master else PosSide.BOTH

    async def read_settings() -> dict:
        resp = await http_client.post("/miniapp/api/notifications", headers=headers)
        assert resp.status == 200
        return await resp.json()

    async def set_enabled(enabled: bool) -> dict:
        resp = await http_client.post(
            "/miniapp/api/notifications/enabled", headers=headers, json={"enabled": enabled}
        )
        assert resp.status == 200, await resp.text()
        return await resp.json()

    initial = await read_settings()
    assert initial["enabled"] is live_app_stack["original_enabled"]
    for forbidden in ("chat_id", "account_id", "payload", "last_error", "event_key", "text"):
        assert forbidden not in initial

    bad = await http_client.post(
        "/miniapp/api/notifications/enabled", headers=headers, json={"enabled": "false"}
    )
    assert bad.status == 400 and (await bad.json())["error"] == "invalid_input"

    assert (await set_enabled(False))["enabled"] is False
    row = await users.by_account(FOLLOWER_ACCOUNT)
    assert row is not None and bool(row["notifications_enabled"]) is False

    ts = int(time.time() * 1000)
    await _open_master_with_stop(
        client, hedge_master, D("0.002"), f"live-notif-m-open-{ts}", f"live-notif-m-stop-{ts}"
    )
    await app.projector.rebuild_full(client, "main")
    await app.reconcile_follower(FOLLOWER_ACCOUNT, reason="test_live_notifications_disabled")
    assert [
        p for p in await client.position_risk(FOLLOWER_ACCOUNT, SYMBOL) if p.position_amt != 0
    ], "copy engine must trade while notifications are disabled"
    assert await _user_outbox_rows(app.db, baseline_max) == [], (
        "disabled notifications must not enqueue user delivery rows"
    )

    assert (await set_enabled(True))["enabled"] is True
    row = await users.by_account(FOLLOWER_ACCOUNT)
    assert row is not None and bool(row["notifications_enabled"]) is True

    await place(
        client,
        "main",
        _order(
            Side.SELL,
            "MARKET",
            D("0.001"),
            f"live-notif-m-close-{ts}",
            position_side=pos_side,
            reduce_only=not hedge_master,
        ),
    )
    await app.projector.rebuild_full(client, "main")
    await app.reconcile_follower(FOLLOWER_ACCOUNT, reason="test_live_notifications_enabled")

    deadline, delivered = time.monotonic() + 15, None
    while time.monotonic() < deadline:
        pending = [
            r
            for r in await _user_outbox_rows(app.db, baseline_max)
            if r["status"] in {"PENDING", "SENDING", "SENT"}
        ]
        if pending:
            delivered = pending[0]
            break
        await asyncio.sleep(0.3)
    assert delivered is not None, "enabled notifications must enqueue a durable outbox row"

    for _ in range(30):
        await worker.process_once()
        cur = next(
            r for r in await _user_outbox_rows(app.db, baseline_max) if r["id"] == delivered["id"]
        )
        if cur["status"] == "SENT":
            break
        assert cur["status"] in {"PENDING", "SENDING"}, cur
        await asyncio.sleep(0.5)
    final = next(
        r for r in await _user_outbox_rows(app.db, baseline_max) if r["id"] == delivered["id"]
    )
    assert final["status"] == "SENT", f"real Bot API delivery failed: {final}"

    after = await read_settings()
    assert after["enabled"] is True and after["last_delivery_at"], "last delivery timestamp missing"

    await flatten(client, "main", hedge_master, "final-m")
    await flatten(client, FOLLOWER_ACCOUNT, live_app_stack["hedge_follower"], "final-f")
