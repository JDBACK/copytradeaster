"""Live acceptance: the close card carries the proven net over real Telegram."""

from __future__ import annotations

import asyncio
import contextlib
import os
import time
from datetime import UTC, datetime
from decimal import Decimal as D

import pytest
from aiogram import Bot

from copytradeaster.application.engine import build_user_event_renderer
from copytradeaster.config import Settings
from copytradeaster.domain.models import PosSide, Side
from copytradeaster.history.composition import build_history_worker
from copytradeaster.notifications.delivery import (
    ensure_user_event_rollout_floor,
    recover_user_events_durable,
)
from copytradeaster.notifications.money import SqliteEpisodeMoneyReader
from copytradeaster.notifications.worker import TelegramOutboxWorker
from copytradeaster.storage.episodes import EpisodeRepository
from copytradeaster.storage.events import EventRepository
from copytradeaster.storage.history import HistoryRepository, HistoryScope
from copytradeaster.storage.repositories import TelegramUserRepo
from tests.testnet.support.live_acceptance import (
    SYMBOL,
    ensure_clean_accounts,
    flatten,
    wait_flat,
)
from tests.testnet.test_builder_engine_attribution_live import _open_master_with_stop, _order
from tests.testnet.test_live_notifications_acceptance import (
    FOLLOWER_ACCOUNT,
    TEST_USER_ID,
    _notif_stack,
)

pytestmark = pytest.mark.testnet

NET_LINE = "Итог сделки:"
FOLLOWER = os.environ.get("NET_CARD_ACCOUNT") or FOLLOWER_ACCOUNT
RETARGETED = FOLLOWER != FOLLOWER_ACCOUNT


@pytest.fixture
async def live_app_stack(tmp_path):
    async with _notif_stack(tmp_path, "live-net-close", with_worker=False) as stack:
        yield stack


async def _delivery_recipient(app) -> tuple[int, int]:
    if RETARGETED:
        row = await app.db.fetchone(
            "SELECT account_id FROM telegram_users WHERE telegram_user_id=?", (TEST_USER_ID,)
        )
        current = None if row is None else row["account_id"]
        if current not in (None, FOLLOWER):
            await app.db.execute_write("UPDATE accounts SET enabled=0 WHERE id=?", (str(current),))
            await TelegramUserRepo(app.db).upsert(
                TEST_USER_ID, TEST_USER_ID, account_id=None, notifications_enabled=True
            )
    return TEST_USER_ID, TEST_USER_ID


async def test_live_close_card_carries_the_proven_net(live_app_stack) -> None:
    app, client, users = live_app_stack["app"], live_app_stack["client"], live_app_stack["users"]
    hedge_master, baseline = live_app_stack["hedge_master"], live_app_stack["outbox_baseline_max"]
    recipient, recipient_chat = await _delivery_recipient(app)

    await app.db.execute_write("DELETE FROM notification_outbox")
    await app.db.execute_write(
        "UPDATE telegram_users SET notifications_enabled=1, blocked_at=NULL, "
        "access_enabled=1 WHERE telegram_user_id=?",
        (recipient,),
    )
    hedge_retargeted: bool | None = None
    if RETARGETED:
        if app.follower_registry.get(FOLLOWER) is None:
            await app.register_follower(FOLLOWER)
        await users.upsert(
            recipient, recipient_chat, role="USER", account_id=FOLLOWER, notifications_enabled=True
        )
        hedge_retargeted = await client.get_position_mode(FOLLOWER)
        await ensure_clean_accounts(client, [(FOLLOWER, hedge_retargeted)], prefix="live-net-flat")

    renderer = build_user_event_renderer(app.db)
    bot = Bot(Settings().telegram_token_value())
    worker = TelegramOutboxWorker(
        bot=bot,
        db=app.db,
        concurrency=1,
        poll_interval=0.2,
        per_chat_interval=0.0,
        max_attempts=3,
        user_events_only=True,
        user_event_renderer=renderer,
    )

    async def _rows_after() -> list[dict]:
        rows = await app.db.fetchall(
            "SELECT * FROM notification_outbox WHERE id>? AND telegram_user_id=? ORDER BY id",
            (baseline, recipient),
        )
        return [dict(r) for r in rows]

    side = PosSide.LONG if hedge_master else PosSide.BOTH
    ts = int(time.time() * 1000)
    floor_row = await app.db.fetchone(
        "SELECT COALESCE(MAX(seq), 0) AS max_seq FROM user_activity_events WHERE account_id=?",
        (FOLLOWER,),
    )
    await app.db.execute_write(
        "INSERT INTO user_event_delivery_state(account_id, environment, scanned_seq, updated_at) "
        "VALUES (?, ?, ?, ?) ON CONFLICT(account_id, environment) DO UPDATE SET "
        "scanned_seq=excluded.scanned_seq, updated_at=excluded.updated_at",
        (FOLLOWER, "testnet", int(floor_row["max_seq"]), ts),
    )
    try:
        await _open_master_with_stop(
            client,
            hedge_master,
            D("0.002"),
            f"live-net-open-{ts}",
            f"live-net-stop-{ts}",
            open_resp="RESULT",
            stop_resp="RESULT",
        )
        await app.projector.rebuild_full(client, "main")
        await app.reconcile_follower(FOLLOWER, reason="live_net_open")
        assert any(p.position_amt != 0 for p in await client.position_risk(FOLLOWER)), (
            "copy entry must land"
        )

        await client.place_order(
            "main",
            _order(
                Side.SELL,
                "MARKET",
                D("0.002"),
                f"live-net-close-{ts}",
                position_side=side,
                reduce_only=not hedge_master,
                new_order_resp_type="RESULT",
            ),
        )

        async def _reconcile_close() -> None:
            await app.projector.rebuild_full(client, "main")
            await app.reconcile_follower(FOLLOWER, reason="live_net_close")

        await wait_flat(client, FOLLOWER, timeout_s=90.0, interval_s=1.0, on_poll=_reconcile_close)

        history_worker = build_history_worker(app)
        scope = HistoryScope(FOLLOWER, "testnet")
        reader = SqliteEpisodeMoneyReader(EpisodeRepository(app.db), HistoryRepository(app.db))
        deadline, money, ref = time.monotonic() + 60, None, None
        while time.monotonic() < deadline:
            fills = await app.db.fetchall(
                "SELECT exchange_trade_id, qty FROM follower_fills "
                "WHERE account_id=? AND symbol=? AND executed_at>=? ORDER BY executed_at DESC",
                (FOLLOWER, SYMBOL, ts),
            )
            for fill in fills:
                allocs = await app.db.fetchall(
                    "SELECT trade_ref FROM follower_episode_allocations "
                    "WHERE account_id=? AND symbol=? AND exchange_trade_id=? AND role='exit'",
                    (FOLLOWER, SYMBOL, str(fill["exchange_trade_id"])),
                )
                if allocs:
                    ref = str(allocs[0]["trade_ref"])
                    break
            if ref is not None:
                money = (await reader.money_for(scope, ref)).get(ref)
                if money is not None and (
                    money.result_state == "net_complete" or "non_usdt_cost" in money.issues
                ):
                    break
            await history_worker.run_once()
            await asyncio.sleep(0.5)
        assert money is not None, "the close event must be published"
        assert money.result_state == "net_complete" or "non_usdt_cost" in money.issues, (
            f"the live account must have a provable or explicitly non-USDT cost set, "
            f"issues={money.issues}"
        )

        floor = await ensure_user_event_rollout_floor(app.db, now=datetime.now(UTC))
        await users.set_notifications_enabled(recipient, True)
        await app.db.execute_write(
            "UPDATE telegram_users SET blocked_at=NULL WHERE telegram_user_id=?", (recipient,)
        )
        await recover_user_events_durable(
            app.db, app.notifier, EventRepository(app.db), [scope], rollout_floor_ms=floor
        )
        row, deadline = None, time.monotonic() + 30
        while time.monotonic() < deadline:
            rows = [
                r
                for r in await _rows_after()
                if r["kind"] == "user.POSITION_CLOSED" and str(r["trade_ref"]) == ref
            ]
            if rows:
                row = rows[0]
                break
            await asyncio.sleep(0.5)
        assert row is not None, f"this trade's episode {ref} must enqueue a durable outbox row"

        rendered = await renderer(row, str(row["text"]))
        if money.result_state == "net_complete":
            now_money = (await reader.money_for(scope, ref)).get(ref)
            assert rendered is not None, f"must re-render: now_money={now_money}"
            assert NET_LINE in rendered and "до комиссий" not in rendered, rendered
            assert now_money is not None and now_money.net is not None, now_money
            assert now_money.net in rendered, (now_money, rendered)
        else:
            assert rendered is None and "PnL до комиссий" in str(row["text"]), row["text"]

        for _ in range(30):
            await worker.process_once()
            current = next(r for r in await _rows_after() if r["id"] == row["id"])
            if current["status"] == "SENT":
                delivered = str(current["text"])
                if money.result_state == "net_complete":
                    deliv_money = (await reader.money_for(scope, ref)).get(ref)
                    assert NET_LINE in delivered, f"delivered={delivered!r} rendered={rendered!r}"
                    assert "до комиссий" not in delivered, delivered
                    assert deliv_money is not None and deliv_money.net is not None, deliv_money
                    assert deliv_money.net in delivered, (deliv_money, delivered)
                else:
                    assert "PnL до комиссий" in delivered and money.net is None, delivered
                break
            assert current["status"] in {"PENDING", "SENDING"}, current
            await asyncio.sleep(0.5)
        else:
            pytest.fail("the close card was not delivered by the real Bot API")
    finally:
        if hedge_retargeted is not None:
            with contextlib.suppress(Exception):
                await flatten(client, FOLLOWER, hedge_retargeted, "post-retarget")
        with contextlib.suppress(Exception):
            await bot.session.close()
