"""Unit tests for NotificationRouter and TelegramOutboxWorker."""

from __future__ import annotations

import asyncio
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest
from aiogram.exceptions import (
    TelegramBadRequest,
    TelegramForbiddenError,
    TelegramNetworkError,
    TelegramRetryAfter,
)
from aiogram.methods import SendMessage

from copytradeaster.notifications.models import NotificationEvent, NotificationSeverity
from copytradeaster.notifications.router import NotificationRouter
from copytradeaster.notifications.worker import TelegramOutboxWorker, trade_keyboard
from copytradeaster.storage.database import Database
from copytradeaster.storage.repositories import (
    AccountRepo,
    CommandRepo,
    NotificationOutboxRepo,
    TelegramUserRepo,
)


class FakeBot:
    def __init__(self, action: Any = None) -> None:
        self.action, self.calls, self.active, self.max_active = action, [], 0, 0

    async def send_message(
        self, *, chat_id: int, text: str, parse_mode: Any = None, reply_markup: Any = None
    ) -> dict[str, Any]:
        self.calls.append((chat_id, text, parse_mode, reply_markup))
        self.active += 1
        self.max_active = max(self.max_active, self.active)
        try:
            if self.action is not None:
                return await self.action(chat_id, text, parse_mode)
            return {"chat_id": chat_id}
        finally:
            self.active -= 1


def telegram_error(error_type: Any, message: str = "fake", retry_after: int = 3) -> Exception:
    method = SendMessage(chat_id=1, text="notification")
    if error_type is TelegramRetryAfter:
        return error_type(method, message, retry_after)
    return error_type(method, message)


def event(
    key: str = "event-1",
    *,
    account_id: str | None = "a1",
    severity: NotificationSeverity = NotificationSeverity.INFO,
    text: str = "safe notification",
) -> NotificationEvent:
    return NotificationEvent(
        event_key=key,
        account_id=account_id,
        kind="status",
        severity=severity,
        text=text,
        created_at=datetime(2026, 8, 23, tzinfo=UTC),
    )


def _router(db: Database, *, admin_ids: Any = ()) -> NotificationRouter:
    return NotificationRouter(db, admin_ids=admin_ids, console=lambda _e: asyncio.sleep(0))


def _worker(db: Database, bot: Any = None, **kw: Any) -> TelegramOutboxWorker:
    return TelegramOutboxWorker(bot=bot or FakeBot(), db=db, **({"per_chat_interval": 0} | kw))


async def setup_owner(
    db: Database, *, account_id: str = "a1", user_id: int = 1, chat_id: int = 101
) -> None:
    await AccountRepo(db).upsert(account_id, "follower", account_id, f"0x{account_id:0<4}")
    await TelegramUserRepo(db).upsert(user_id, chat_id, account_id=account_id)


async def _wait_drained(worker: TelegramOutboxWorker) -> None:
    for _ in range(500):
        c = await worker.status()
        if c["PENDING"] == 0 and c["SENDING"] == 0:
            break
        await asyncio.sleep(0.002)


async def _outbox_keys(db: Database) -> set[str]:
    return {r["event_key"] for r in await db.fetchall("SELECT event_key FROM notification_outbox")}


async def _row(db: Database, key: str) -> Any:
    return await db.fetchone("SELECT * FROM notification_outbox WHERE event_key=?", (key,))


async def _age_row(db: Database, key: str, status: str = "SENT", days: int = 30) -> None:
    ts = (datetime.now(UTC) - timedelta(days=days)).isoformat()
    await db.execute_write(
        "UPDATE notification_outbox SET status=?, updated_at=? WHERE event_key=?", (status, ts, key)
    )


async def test_account_and_global_routing_with_critical_admins(db: Database) -> None:
    await setup_owner(db)
    users = TelegramUserRepo(db)
    await users.upsert(10, 110, role="ADMIN")
    await users.upsert(11, 111, role="ADMIN")
    r = _router(db, admin_ids=[10, 11])
    await r.emit(event("normal"))
    await r.emit(event("critical", severity=NotificationSeverity.CRITICAL))
    await r.emit(event("global", account_id=None))
    rows = await db.fetchall("SELECT event_key, telegram_user_id FROM notification_outbox")
    assert {(x["event_key"], x["telegram_user_id"]) for x in rows} == {
        ("normal", 1),
        ("critical", 1),
        ("critical", 10),
        ("critical", 11),
        ("global", 10),
        ("global", 11),
    }


async def test_owner_who_is_also_configured_admin_gets_one_critical_row(db: Database) -> None:
    await setup_owner(db)
    await _router(db, admin_ids=[1]).emit(
        event("owner-admin", severity=NotificationSeverity.CRITICAL)
    )
    rows = await db.fetchall(
        "SELECT telegram_user_id FROM notification_outbox WHERE event_key='owner-admin'"
    )
    assert [r["telegram_user_id"] for r in rows] == [1]


async def test_disabled_or_blocked_recipients_are_not_enqueued(db: Database) -> None:
    await setup_owner(db)
    users = TelegramUserRepo(db)
    await users.upsert(2, 102, role="ADMIN")
    await users.set_notifications_enabled(1, False)
    await users.disable_notifications(2)
    r = _router(db, admin_ids=[2])
    await r.emit(event("disabled-owner"))
    await r.emit(event("disabled-global", account_id=None))
    assert (await db.fetchone("SELECT COUNT(*) AS count FROM notification_outbox"))["count"] == 0


async def test_duplicate_event_is_one_row_per_recipient(db: Database) -> None:
    await setup_owner(db)
    r = _router(db)
    await r.emit(event("duplicate"))
    await r.emit(event("duplicate", text="second delivery attempt"))
    rows = await db.fetchall("SELECT text FROM notification_outbox WHERE event_key='duplicate'")
    assert [row["text"] for row in rows] == ["safe notification"]


async def test_retry_after_reschedules_without_terminal_failure(db: Database) -> None:
    await setup_owner(db)
    await _router(db).emit(event())

    async def retry_after(_c: Any, _t: Any, _p: Any) -> None:
        raise telegram_error(TelegramRetryAfter, retry_after=4)

    assert await _worker(db, FakeBot(retry_after), retry_jitter=0).process_once()
    row = await _row(db, "event-1")
    assert row["status"] == "PENDING" and row["last_error"] == "telegram_retry_after"
    assert datetime.fromisoformat(row["available_at"]) > datetime.now(UTC)


async def test_network_retry_is_bounded_and_bad_request_is_terminal(db: Database) -> None:
    await setup_owner(db)
    r = _router(db)
    await r.emit(event("network", text="network"))
    await r.emit(event("bad", text="bad"))

    async def sender(_c: Any, text: str, _p: Any) -> None:
        raise telegram_error(TelegramNetworkError if text == "network" else TelegramBadRequest)

    w = _worker(db, FakeBot(sender), max_attempts=2, retry_base=0, retry_jitter=0)
    for _ in range(3):
        await w.process_once()
    net, bad = await _row(db, "network"), await _row(db, "bad")
    assert net["status"] == "FAILED" and net["last_error"] == "transport_error"
    assert bad["status"] == "FAILED" and bad["last_error"] == "telegram_bad_request"


async def test_forbidden_disables_only_one_recipient_and_worker_continues(db: Database) -> None:
    await setup_owner(db, account_id="a1", user_id=1, chat_id=101)
    await setup_owner(db, account_id="a2", user_id=2, chat_id=102)
    r = _router(db)
    await r.emit(event("blocked", account_id="a1"))
    await r.emit(event("healthy", account_id="a2"))

    async def sender(cid: int, _t: Any, _p: Any) -> None:
        if cid == 101:
            raise telegram_error(TelegramForbiddenError)

    w = _worker(db, FakeBot(sender))
    await w.process_once()
    await w.process_once()
    assert (await _row(db, "blocked"))["status"] == "FAILED"
    assert (await _row(db, "healthy"))["status"] == "SENT"
    assert (await TelegramUserRepo(db).get(1))["notifications_enabled"] == 0
    assert (await TelegramUserRepo(db).get(2))["notifications_enabled"] == 1


async def test_worker_sends_plain_text_bounded_and_parse_mode_none(db: Database) -> None:
    await setup_owner(db)
    await _router(db).emit(event("long", text="x" * 5000))
    bot = FakeBot()
    await _worker(db, bot).process_once()
    assert len(bot.calls) == 1 and len(bot.calls[0][1]) == 4096 and bot.calls[0][2] is None


async def test_same_chat_is_serialized_and_paced(db: Database) -> None:
    await setup_owner(db)
    r = _router(db)
    await r.emit(event("paced-1", text="first"))
    await r.emit(event("paced-2", text="second"))
    sent_at: list[float] = []

    async def sender(_c: Any, _t: Any, _p: Any) -> None:
        sent_at.append(asyncio.get_running_loop().time())
        await asyncio.sleep(0.005)

    w = _worker(db, FakeBot(sender), concurrency=2, per_chat_interval=0.02, poll_interval=0.001)
    await w.start()
    try:
        await _wait_drained(w)
    finally:
        await w.stop(timeout=2)
    assert len(sent_at) == 2 and sent_at[1] - sent_at[0] >= 0.018


async def test_recipient_outbox_summary_has_counts_and_last_sent_only(db: Database) -> None:
    await setup_owner(db)
    r = _router(db)
    await r.emit(event("summary-1", text="first"))
    await r.emit(event("summary-2", text="second"))
    await _worker(db).process_once()
    summary = await NotificationOutboxRepo(db).counts_for_user(1)
    assert (summary["PENDING"], summary["SENT"], summary["TOTAL"]) == (1, 1, 2)
    assert isinstance(summary["last_sent_at"], str) and "text" not in summary
    assert await NotificationOutboxRepo(db).counts_for_user(999) == {
        "PENDING": 0,
        "SENDING": 0,
        "SENT": 0,
        "FAILED": 0,
        "last_sent_at": None,
        "TOTAL": 0,
    }


async def test_worker_start_stop_is_concurrent_idempotent(db: Database) -> None:
    w = _worker(db, concurrency=2, poll_interval=0.001)
    await asyncio.gather(w.start(), w.start())
    assert (await w.status())["WORKER_TASKS"] == 2
    await asyncio.gather(w.stop(timeout=1), w.stop(timeout=1))
    st = await w.status()
    assert st["STARTED"] == 0 and st["WORKER_TASKS"] == 0
    await w.start()
    assert (await w.status())["WORKER_TASKS"] == 2
    await w.stop(timeout=1)


async def test_stop_timeout_leaves_claimed_row_recoverable_by_lease(db: Database) -> None:
    await setup_owner(db)
    await _router(db).emit(event("cancelled"))
    blocked = asyncio.Event()

    async def sender(_c: Any, _t: Any, _p: Any) -> None:
        await blocked.wait()

    w = _worker(db, FakeBot(sender), concurrency=1, poll_interval=0.001, lease_seconds=1)
    await w.start()
    for _ in range(100):
        if (await w.status())["SENDING"] == 1:
            break
        await asyncio.sleep(0.002)
    assert (await w.status())["SENDING"] == 1
    await w.stop(timeout=0.01)
    assert (await _row(db, "cancelled"))["status"] == "SENDING"

    now2, outbox = datetime.now(UTC) + timedelta(seconds=2), NotificationOutboxRepo(db)
    await outbox.recover_expired(now=now2)
    rec = await outbox.claim_one("recovery", now=now2)
    assert rec is not None and rec["status"] == "SENDING"
    assert await outbox.fail(rec["id"], "test", worker_id="recovery")


async def test_restart_recovers_pending_and_expired_sending(db: Database) -> None:
    await setup_owner(db)
    await _router(db).emit(event("restart"))
    row = await NotificationOutboxRepo(db).claim_one("crashed", lease_seconds=30)
    assert row is not None
    await db.execute_write(
        "UPDATE notification_outbox SET lease_until='2020-01-01T00:00:00+00:00', status='SENDING'"
        " WHERE id=?",
        (row["id"],),
    )
    assert await _worker(db).process_once()
    assert (await _row(db, "restart"))["status"] == "SENT"


async def test_two_workers_atomic_claim_one_row(db: Database) -> None:
    await setup_owner(db)
    await _router(db).emit(event("one-row"))
    calls = 0

    async def sender(_c: Any, _t: Any, _p: Any) -> None:
        nonlocal calls
        calls += 1
        await asyncio.sleep(0.02)

    await asyncio.gather(
        _worker(db, FakeBot(sender), worker_id="w1").process_once(),
        _worker(db, FakeBot(sender), worker_id="w2").process_once(),
    )
    assert calls == 1 and (await _row(db, "one-row"))["status"] == "SENT"


async def test_hundred_recipient_burst_is_bounded_by_worker_tasks(db: Database) -> None:
    users = TelegramUserRepo(db)
    for uid in range(100):
        await users.upsert(uid + 1, 10_000 + uid, role="ADMIN")
    await _router(db, admin_ids=range(1, 101)).emit(event("burst", account_id=None))
    bot = FakeBot()
    w = _worker(db, bot, concurrency=4, poll_interval=0.001)
    await w.start()
    try:
        await _wait_drained(w)
    finally:
        await w.stop(timeout=2)
    assert len(bot.calls) == 100 and bot.max_active <= 4


async def test_confirmed_command_recovery_is_safe_and_idempotent(db: Database) -> None:
    await setup_owner(db)
    cmds = CommandRepo(db)
    await cmds.insert(
        "cmd-1", "a1", None, "MARKET_OPEN", '{"private_key":"must-not-leak"}', 1, "client-1"
    )
    await cmds.set_status("cmd-1", "CONFIRMED", last_error="raw exchange error")
    await cmds.insert("cmd-old", "a1", None, "OLD_COMMAND", '{"payload":"old"}', 1, "client-old")
    await cmds.set_status("cmd-old", "CONFIRMED")
    await db.execute_write(
        "UPDATE execution_commands SET updated_at='2020-01-01T00:00:00+00:00'"
        " WHERE command_key='cmd-old'"
    )
    r, cutoff = _router(db), datetime(2026, 1, 1, tzinfo=UTC)
    assert [row["command_key"] for row in await cmds.confirmed(since=cutoff)] == ["cmd-1"]
    assert await r.recover_confirmed_commands(cmds, since=cutoff) == 1
    assert await r.recover_confirmed_commands(cmds, since=cutoff) == 0
    row = await _row(db, "command:cmd-1")
    assert row is not None and await _row(db, "command:cmd-old") is None
    assert "private_key" not in row["text"] and "raw exchange error" not in row["text"]
    assert "Открыта позиция" in row["text"]


async def test_router_enqueue_does_not_call_bot_sender(db: Database) -> None:
    await setup_owner(db)
    r = _router(db)
    await r.emit(event("outage"))
    assert (await r.backlog())["PENDING"] == 1


def test_trade_keyboard_needs_proven_ref_known_action_and_base_url() -> None:
    for args in (
        (None, None, None),
        ("ref-1", None, "https://example.com"),
        ("ref-1", "bogus", "https://example.com"),
        ("", "open_trade", "https://example.com"),
        ("ref-1", "open_trade", None),
    ):
        assert trade_keyboard(*args) is None
    markup = trade_keyboard("ref-1", "open_trade", "https://example.com/")
    assert markup is not None
    (btn,) = markup.inline_keyboard[0]
    assert btn.text == "Открыть сделку" and btn.web_app is not None and "ref-1" in btn.web_app.url


async def test_worker_attaches_button_only_for_structured_rows(db: Database) -> None:
    await setup_owner(db, chat_id=1)
    outbox = NotificationOutboxRepo(db)
    await outbox.enqueue(
        "evt-structured",
        1,
        1,
        "user.POSITION_CLOSED",
        "INFO",
        "Закрыта BTCUSDT",
        account_id="a1",
        trade_ref="ref-1",
        action="open_trade",
    )
    await outbox.enqueue(
        "evt-legacy", 1, 1, "execution.confirmed", "INFO", "legacy text", account_id="a1"
    )
    bot = FakeBot()
    w = _worker(db, bot, webapp_base_url="https://example.com", trade_links_enabled=True)
    assert await w.process_once() and await w.process_once()
    by_text = {c[1]: c[3] for c in bot.calls}
    assert by_text["Закрыта BTCUSDT"] is not None and by_text["legacy text"] is None


async def test_prune_terminal_removes_only_old_terminal_rows(db: Database) -> None:
    await setup_owner(db)
    outbox = NotificationOutboxRepo(db)
    for k, text in (("old-sent", "old"), ("new-sent", "new"), ("pending", "wait")):
        await outbox.enqueue(k, 1, 101, "k", "INFO", text, account_id="a1")
    await _age_row(db, "old-sent", "SENT", 30)
    await db.execute_write(
        "UPDATE notification_outbox SET status='SENT' WHERE event_key='new-sent'"
    )
    assert await outbox.prune_terminal(before=datetime.now(UTC) - timedelta(days=7)) == 1
    assert await _outbox_keys(db) == {"new-sent", "pending"}
    with pytest.raises(ValueError):
        await outbox.prune_terminal(before=datetime.now(UTC), statuses=("PENDING",))
    with pytest.raises(ValueError):
        await outbox.prune_terminal(before=datetime.now(UTC), limit=0)


async def test_prune_terminal_applies_failed_thirty_day_floor(db: Database) -> None:
    await setup_owner(db)
    outbox, now = NotificationOutboxRepo(db), datetime.now(UTC)
    for key, status, age in (
        ("failed-young", "FAILED", 10),
        ("failed-old", "FAILED", 40),
        ("sent-old", "SENT", 8),
    ):
        await outbox.enqueue(key, 1, 101, "k", "INFO", key, account_id="a1")
        await _age_row(db, key, status, age)
    assert await outbox.prune_terminal(before=now - timedelta(days=30), statuses=("FAILED",)) == 1
    assert await _outbox_keys(db) == {"failed-young", "sent-old"}
    assert await outbox.prune_terminal(before=now - timedelta(days=7), statuses=("SENT",)) == 1
    assert await _outbox_keys(db) == {"failed-young"}


async def test_worker_start_prunes_old_terminal_rows(db: Database) -> None:
    await setup_owner(db)
    await NotificationOutboxRepo(db).enqueue(
        "stale-sent", 1, 101, "k", "INFO", "stale", account_id="a1"
    )
    await _age_row(db, "stale-sent", "SENT", 30)
    w = _worker(db, concurrency=1)
    await w.start()
    try:
        assert await _row(db, "stale-sent") is None
    finally:
        await w.stop()


async def test_worker_maintenance_tick_prunes_without_restart(db: Database) -> None:
    await setup_owner(db)
    w = _worker(db, concurrency=1, poll_interval=3600, maintenance_interval=0.02)
    await w.start()
    try:
        await NotificationOutboxRepo(db).enqueue(
            "tick-sent", 1, 101, "k", "INFO", "stale", account_id="a1"
        )
        await _age_row(db, "tick-sent", "SENT", 30)
        for _ in range(100):
            if await _row(db, "tick-sent") is None:
                break
            await asyncio.sleep(0.02)
        assert await _row(db, "tick-sent") is None
    finally:
        await w.stop()
