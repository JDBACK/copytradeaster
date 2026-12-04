"""C6 regression: durable user-event delivery cursor + trade-link gate."""

from __future__ import annotations

import asyncio
from datetime import UTC, datetime
from typing import Any

import pytest

from copytradeaster.application.engine import (
    NOTIFICATION_RECOVERY_FLOOR_KEY,
    _build_worker,
    recover_notification_outbox,
)
from copytradeaster.notifications import delivery as _deliv
from copytradeaster.notifications.delivery import (
    USER_EVENT_DELIVERY_ROLLOUT_FLOOR_KEY,
    ensure_user_event_rollout_floor,
    load_scanned_seq,
    recover_user_events_durable,
)
from copytradeaster.notifications.router import NotificationRouter
from copytradeaster.notifications.worker import TelegramOutboxWorker
from copytradeaster.storage.database import Database
from copytradeaster.storage.events import EventRepository, StoredEvent, UserEvent
from copytradeaster.storage.history import HistoryScope
from copytradeaster.storage.repositories import (
    AccountRepo,
    CommandRepo,
    NotificationOutboxRepo,
    SettingsRepo,
    TelegramUserRepo,
)
from tests.conftest import make_settings

_CLOSED_FACTS = {
    "symbol": "BTCUSDT",
    "side": "LONG",
    "entry_price": "62400",
    "exit_price": "64100",
    "realized_gross": "18.42",
    "duration_ms": 8_280_000,
}


async def _setup_owner(
    db: Database, account_id: str = "a1", user_id: int = 1, chat_id: int = 101
) -> None:
    await AccountRepo(db).upsert(account_id, "follower", account_id, f"0x{user_id:040d}")
    await TelegramUserRepo(db).upsert(user_id, chat_id, account_id=account_id)


async def _seed_closed(
    events: EventRepository,
    scope: HistoryScope,
    name: str,
    *,
    recorded_ms: int,
    eligible: bool = True,
) -> None:
    await events.record(
        scope,
        kind="POSITION_CLOSED",
        occurred_at=recorded_ms,
        recorded_at=recorded_ms,
        facts=dict(_CLOSED_FACTS),
        dedup_key=f"evt:c6:{scope.account_id}:{name}",
        trade_ref=f"trade-{scope.account_id}-{name}",
        notify_eligible=eligible,
    )


async def _outbox_count(db: Database) -> int:
    row = await db.fetchone("SELECT COUNT(*) AS n FROM notification_outbox")
    assert row is not None
    return int(row["n"])


def _router(db: Database) -> NotificationRouter:
    return NotificationRouter(db, console=lambda _e: asyncio.sleep(0))


def _ms(day: int) -> int:
    return int(datetime(2026, 9, day, tzinfo=UTC).timestamp() * 1000)


class _CaptureBot:
    def __init__(self) -> None:
        self.calls: list[dict[str, Any]] = []

    async def send_message(
        self, *, chat_id: int, text: str, parse_mode: Any = None, reply_markup: Any = None
    ) -> dict[str, bool]:
        self.calls.append({"chat_id": chat_id, "text": text, "reply_markup": reply_markup})
        return {"ok": True}


class _StubEvents:
    def __init__(self, rows: list[StoredEvent]) -> None:
        self._rows = rows

    async def max_seq(self, _scope: HistoryScope) -> int:
        return max(s.seq for s in self._rows)

    async def list_owned(
        self, _scope: HistoryScope, *, after_seq: int = 0, limit: int = 50
    ) -> list[StoredEvent]:
        return [s for s in self._rows if s.seq > after_seq][:limit]


def _stored(seq: int, *, kind: Any, eligible: bool = True) -> StoredEvent:
    base = _ms(4)
    ev = UserEvent(
        f"c6-broken-{seq}",
        kind,
        "ref-1" if kind == "POSITION_CLOSED" else None,
        base,
        base,
        dict(_CLOSED_FACTS) if kind == "POSITION_CLOSED" else {"symbol": "BTCUSDT"},
        f"c6-broken-{seq}",
        eligible,
    )
    return StoredEvent(HistoryScope("a1", "testnet"), ev, seq)


async def test_durable_sweep_survives_mid_sweep_crash_without_skips_or_doubles(
    db: Database,
) -> None:
    owners = (("a1", 1, 101), ("a2", 2, 102), ("a3", 3, 103))
    for aid, uid, cid in owners:
        await _setup_owner(db, aid, uid, cid)
    events, base_ms, eligible, ineligible = EventRepository(db), _ms(1), 0, 0
    for aid, _, _ in owners:
        scope = HistoryScope(aid, "testnet")
        for i in range(201 if aid == "a3" else 400):
            await _seed_closed(events, scope, f"e{i}", recorded_ms=base_ms + i)
            eligible += 1
            if i % 40 == 0:
                await _seed_closed(
                    events, scope, f"silent{i}", recorded_ms=base_ms + i, eligible=False
                )
                ineligible += 1
    assert eligible == 1001
    router = _router(db)
    scopes = [HistoryScope(aid, "testnet") for aid, _, _ in owners]

    first = await recover_user_events_durable(db, router, events, scopes, budget=500)
    assert first.budget_exhausted is True and first.blocked_unrenderable == 0
    assert first.recovered + first.skipped_ineligible + first.skipped_no_recipient == 500
    maxima = [await events.max_seq(s) for s in scopes]
    cursors = [await load_scanned_seq(db, s) for s in scopes]
    assert cursors[0] == maxima[0] and 0 < cursors[1] < maxima[1] and cursors[2] == 0
    assert await _outbox_count(db) == first.recovered and first.recovered < eligible

    second = await recover_user_events_durable(db, router, events, scopes)
    assert second.budget_exhausted is False
    assert first.recovered + second.recovered == eligible
    assert first.skipped_ineligible + second.skipped_ineligible == ineligible
    assert await _outbox_count(db) == eligible
    for s in scopes:
        assert await load_scanned_seq(db, s) == await events.max_seq(s)
    assert (
        await db.fetchall(
            "SELECT event_key, COUNT(*) AS n FROM notification_outbox "
            "GROUP BY event_key HAVING n > 1"
        )
        == []
    )

    third = await recover_user_events_durable(db, router, events, scopes)
    assert third.recovered == 0 and await _outbox_count(db) == eligible


async def test_first_enable_records_rollout_floor_and_keeps_old_rows_silent(db: Database) -> None:
    await _setup_owner(db)
    events, scope, t0 = (
        EventRepository(db),
        HistoryScope("a1", "testnet"),
        datetime(2026, 9, 2, tzinfo=UTC),
    )
    old_ms = int(t0.timestamp() * 1000) - 60_000
    for i in range(3):
        await _seed_closed(events, scope, f"old-{i}", recorded_ms=old_ms + i)
    router = _router(db)

    await recover_notification_outbox(db, router, now=t0, enable_user_event_delivery=True)
    assert await _outbox_count(db) == 0
    assert await SettingsRepo(db).get_flag(NOTIFICATION_RECOVERY_FLOOR_KEY) == t0.isoformat()
    assert await SettingsRepo(db).get_flag(USER_EVENT_DELIVERY_ROLLOUT_FLOOR_KEY) == t0.isoformat()

    await CommandRepo(db).insert("new-command", "a1", None, "MARKET_OPEN", "{}", 1, None)
    cmd_t = datetime(2026, 9, 2, 0, 0, 30, tzinfo=UTC).isoformat()
    await db.execute_write(
        "UPDATE execution_commands SET status='CONFIRMED', created_at=?, updated_at=? "
        "WHERE command_key='new-command'",
        (cmd_t, cmd_t),
    )
    new_ms = int(t0.timestamp() * 1000) + 1_000
    for i in range(2):
        await _seed_closed(events, scope, f"new-{i}", recorded_ms=new_ms + i)

    await recover_notification_outbox(
        db, router, now=datetime(2026, 9, 3, tzinfo=UTC), enable_user_event_delivery=True
    )
    rows = await db.fetchall("SELECT event_key FROM notification_outbox ORDER BY id")
    fresh = await events.list_owned(scope, after_seq=3, limit=2)
    assert [r["event_key"] for r in rows] == [
        "command:new-command",
        f"user-event:{fresh[0].event.event_ref}",
        f"user-event:{fresh[1].event.event_ref}",
    ]
    assert await SettingsRepo(db).get_flag(USER_EVENT_DELIVERY_ROLLOUT_FLOOR_KEY) == t0.isoformat()


async def test_notification_recovery_uses_selected_network_environment(db: Database) -> None:
    await _setup_owner(db)
    router, t0 = _router(db), datetime(2026, 9, 2, tzinfo=UTC)
    await recover_notification_outbox(
        db, router, now=t0, enable_user_event_delivery=True, environment="mainnet"
    )
    events, main_s, test_s = (
        EventRepository(db),
        HistoryScope("a1", "mainnet"),
        HistoryScope("a1", "testnet"),
    )
    rec_ms = int(t0.timestamp() * 1000) + 1_000
    await _seed_closed(events, main_s, "mainnet", recorded_ms=rec_ms)
    await _seed_closed(events, test_s, "testnet", recorded_ms=rec_ms)

    await recover_notification_outbox(
        db,
        router,
        now=datetime(2026, 9, 3, tzinfo=UTC),
        enable_user_event_delivery=True,
        environment="mainnet",
    )
    rows = await db.fetchall("SELECT event_key FROM notification_outbox ORDER BY id")
    main_ev = await events.list_owned(main_s, limit=1)
    assert [r["event_key"] for r in rows] == [f"user-event:{main_ev[0].event.event_ref}"]
    assert await load_scanned_seq(db, main_s) == await events.max_seq(main_s)
    assert await load_scanned_seq(db, test_s) == 0


async def test_production_worker_without_trade_links_stays_text_only(db: Database) -> None:
    await _setup_owner(db, chat_id=1)
    await NotificationOutboxRepo(db).enqueue(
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
    bot = _CaptureBot()
    cfg = make_settings(
        db_path=db.path, miniapp_public_url="https://example.com", miniapp_enabled=False
    )
    assert await _build_worker(bot, db, cfg).process_once() is True
    assert len(bot.calls) == 1 and bot.calls[0]["reply_markup"] is None
    row = await db.fetchone(
        "SELECT status, trade_ref, action FROM notification_outbox WHERE event_key='evt-structured'"
    )
    assert row is not None and (row["status"], row["trade_ref"], row["action"]) == (
        "SENT",
        "ref-1",
        "open_trade",
    )


async def test_trade_links_capability_enables_button(db: Database) -> None:
    await _setup_owner(db, chat_id=1)
    await NotificationOutboxRepo(db).enqueue(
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
    bot = _CaptureBot()
    worker = TelegramOutboxWorker(
        bot=bot,
        db=db,
        per_chat_interval=0,
        webapp_base_url="https://example.com",
        trade_links_enabled=True,
    )
    assert await worker.process_once() is True and len(bot.calls) == 1
    markup = bot.calls[0]["reply_markup"]
    assert markup is not None
    (btn,) = markup.inline_keyboard[0]
    assert btn.text == "Открыть сделку" and btn.web_app is not None and "ref-1" in btn.web_app.url


async def test_unrenderable_row_blocks_without_silent_skip(db: Database) -> None:
    await _setup_owner(db)
    router, scope = _router(db), HistoryScope("a1", "testnet")
    stub: Any = _StubEvents([_stored(1, kind="POSITION_CLOSED"), _stored(2, kind="FUTURE_KIND")])
    first = await recover_user_events_durable(db, router, stub, [scope])
    assert (first.recovered, first.blocked_unrenderable) == (1, 1)
    assert await load_scanned_seq(db, scope) == 1 and await _outbox_count(db) == 1

    second = await recover_user_events_durable(db, router, stub, [scope])
    assert (second.recovered, second.blocked_unrenderable) == (0, 1)
    assert await load_scanned_seq(db, scope) == 1 and await _outbox_count(db) == 1


async def test_console_only_sweep_advances_without_enqueueing(db: Database) -> None:
    await _setup_owner(db)
    events, scope, base_ms = EventRepository(db), HistoryScope("a1", "testnet"), _ms(5)
    for i in range(2):
        await _seed_closed(events, scope, f"muted-{i}", recorded_ms=base_ms + i)
    muted = await recover_user_events_durable(db, None, events, [scope])
    assert (muted.recovered, muted.skipped_no_recipient) == (0, 2)
    assert await _outbox_count(db) == 0 and await load_scanned_seq(
        db, scope
    ) == await events.max_seq(scope)

    for i in range(2):
        await _seed_closed(events, scope, f"live-{i}", recorded_ms=base_ms + 100 + i)
    live = await recover_user_events_durable(db, _router(db), events, [scope])
    assert live.recovered == 2 and await _outbox_count(db) == 2


async def test_durable_sweep_skips_foreign_and_empty_scopes(db: Database) -> None:
    await _setup_owner(db)
    events, scope, router = EventRepository(db), HistoryScope("a1", "testnet"), _router(db)
    await _seed_closed(events, scope, "kept", recorded_ms=_ms(6))
    assert (await recover_user_events_durable(db, router, events, [])).recovered == 0
    bad_scopes: Any = ["not-a-scope"]
    foreign = await recover_user_events_durable(db, router, events, bad_scopes)
    assert (foreign.recovered, foreign.skipped_no_recipient) == (0, 0)
    assert await _outbox_count(db) == 0 and await load_scanned_seq(db, scope) == 0


async def test_durable_sweep_rejects_bad_bounds(db: Database) -> None:
    events, scope = EventRepository(db), HistoryScope("a1", "testnet")
    with pytest.raises(ValueError):
        await recover_user_events_durable(db, _router(db), events, [scope], rollout_floor_ms=-1)
    with pytest.raises(ValueError):
        await recover_user_events_durable(db, _router(db), events, [scope], budget=-1)
    bad_scope: Any = "not-a-scope"
    with pytest.raises(ValueError):
        await load_scanned_seq(db, bad_scope)


async def test_commit_crash_before_and_after_atomic_commit_is_idempotent(
    db: Database, monkeypatch: pytest.MonkeyPatch
) -> None:
    await _setup_owner(db, chat_id=1)
    events, scope, base_ms = EventRepository(db), HistoryScope("a1", "testnet"), _ms(8)
    for i in range(3):
        await _seed_closed(events, scope, f"crash-{i}", recorded_ms=base_ms + i)

    orig = _deliv._commit_batch

    async def fail_commit(*_a: Any, **_kw: Any) -> None:
        raise RuntimeError("crash before commit")

    monkeypatch.setattr(_deliv, "_commit_batch", fail_commit)
    with pytest.raises(RuntimeError, match="crash before commit"):
        await recover_user_events_durable(db, _router(db), events, [scope])
    assert await _outbox_count(db) == 0 and await load_scanned_seq(db, scope) == 0

    monkeypatch.setattr(_deliv, "_commit_batch", orig)
    rep = await recover_user_events_durable(db, _router(db), events, [scope])
    assert (rep.recovered, await _outbox_count(db)) == (3, 3)
    assert await load_scanned_seq(db, scope) == await events.max_seq(scope)
    replay = await recover_user_events_durable(db, _router(db), events, [scope])
    assert replay.recovered == 0 and await _outbox_count(db) == 3


async def test_toggle_fence_skips_events_recorded_while_disabled(db: Database) -> None:
    await _setup_owner(db, chat_id=1)
    events, scope, users, router = (
        EventRepository(db),
        HistoryScope("a1", "testnet"),
        TelegramUserRepo(db),
        _router(db),
    )
    await ensure_user_event_rollout_floor(db, now=datetime(2026, 9, 9, tzinfo=UTC))
    assert await users.set_notifications_enabled(1, False) is True
    await _seed_closed(events, scope, "muted", recorded_ms=_ms(9))
    assert await users.set_notifications_enabled(1, True) is True

    rep = await recover_user_events_durable(db, router, events, [scope])
    assert (rep.recovered, await _outbox_count(db)) == (0, 0)
    await _seed_closed(events, scope, "live", recorded_ms=_ms(9) + 1_000)
    live = await recover_user_events_durable(db, router, events, [scope])
    assert (live.recovered, await _outbox_count(db)) == (1, 1)


async def test_toggle_between_prepare_and_commit_skips_muted_rows(
    db: Database, monkeypatch: pytest.MonkeyPatch
) -> None:
    await _setup_owner(db, chat_id=1)
    events, scope, users, router = (
        EventRepository(db),
        HistoryScope("a1", "testnet"),
        TelegramUserRepo(db),
        _router(db),
    )
    await ensure_user_event_rollout_floor(db, now=datetime(2026, 9, 9, tzinfo=UTC))
    await _seed_closed(events, scope, "race", recorded_ms=_ms(9))
    orig = router.prepare_user_event_notification

    async def prep_disable(stored, *, scope=None):
        planned = await orig(stored, scope=scope)
        await users.set_notifications_enabled(1, False)
        return planned

    monkeypatch.setattr(router, "prepare_user_event_notification", prep_disable)
    rep = await recover_user_events_durable(db, router, events, [scope])
    assert (rep.recovered, await _outbox_count(db)) == (1, 0)
    assert await load_scanned_seq(db, scope) == await events.max_seq(scope)

    await users.set_notifications_enabled(1, True)
    await _seed_closed(events, scope, "race-2", recorded_ms=_ms(9) + 1_000)

    async def prep_cycle(stored, *, scope=None):
        planned = await orig(stored, scope=scope)
        await users.set_notifications_enabled(1, False)
        await users.set_notifications_enabled(1, True)
        return planned

    monkeypatch.setattr(router, "prepare_user_event_notification", prep_cycle)
    rep2 = await recover_user_events_durable(db, router, events, [scope])
    assert (rep2.recovered, await _outbox_count(db)) == (1, 0)


async def test_noop_enable_keeps_pending_events_deliverable(db: Database) -> None:
    await _setup_owner(db, chat_id=1)
    events, scope = EventRepository(db), HistoryScope("a1", "testnet")
    await ensure_user_event_rollout_floor(db, now=datetime(2026, 9, 9, tzinfo=UTC))
    await _seed_closed(events, scope, "waiting", recorded_ms=_ms(9))
    assert await TelegramUserRepo(db).set_notifications_enabled(1, True) is True
    assert await load_scanned_seq(db, scope) == 0
    rep = await recover_user_events_durable(db, _router(db), events, [scope])
    assert (rep.recovered, await _outbox_count(db)) == (1, 1)


async def test_disable_marks_pending_outbox_recipient_disabled(db: Database) -> None:
    await _setup_owner(db, chat_id=1)
    await NotificationOutboxRepo(db).enqueue(
        "evt-pending",
        1,
        1,
        "user.POSITION_CLOSED",
        "INFO",
        "Закрыта BTCUSDT",
        account_id="a1",
        trade_ref="ref-1",
        action="open_trade",
    )
    assert await TelegramUserRepo(db).set_notifications_enabled(1, False) is True
    row = await db.fetchone(
        "SELECT status, last_error FROM notification_outbox WHERE event_key='evt-pending'"
    )
    assert row is not None and (row["status"], row["last_error"]) == (
        "FAILED",
        "recipient_disabled",
    )


async def test_commit_batch_keeps_cursor_monotonic(db: Database) -> None:
    await _setup_owner(db, chat_id=1)
    events, scope = EventRepository(db), HistoryScope("a1", "testnet")
    await ensure_user_event_rollout_floor(db, now=datetime(2026, 9, 9, tzinfo=UTC))
    await _seed_closed(events, scope, "mono", recorded_ms=_ms(9))
    await recover_user_events_durable(db, _router(db), events, [scope])
    high = await load_scanned_seq(db, scope)
    assert high > 0
    await _deliv._commit_batch(db, scope, [], 1)
    assert await load_scanned_seq(db, scope) == high
