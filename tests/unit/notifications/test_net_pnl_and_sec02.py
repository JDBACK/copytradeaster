"""Regression tests for P0-NET-PNL (Seam C), SEC-02 notification revocation, and P1-NOTIF-DB."""

from __future__ import annotations

import asyncio
from datetime import UTC, datetime
from decimal import Decimal
from pathlib import Path

import pytest

from copytradeaster.application.models import EpisodeMoneyView, MoneyComponent, MoneyState
from copytradeaster.notifications.delivery import (
    ensure_user_event_rollout_floor,
    recover_user_events_durable,
)
from copytradeaster.notifications.formatter import _format_decimal
from copytradeaster.notifications.models import NotificationEvent, NotificationSeverity
from copytradeaster.notifications.router import NotificationRouter
from copytradeaster.notifications.trade_cards import (
    format_user_event,
    rewrite_closed_card_with_net,
)
from copytradeaster.notifications.worker import TelegramOutboxWorker
from copytradeaster.storage.database import Database
from copytradeaster.storage.events import EventRepository, StoredEvent, UserEvent
from copytradeaster.storage.history import HistoryScope
from copytradeaster.storage.repositories import (
    AccountRepo,
    NotificationOutboxRepo,
    TelegramUserRepo,
)


def _money(
    *,
    gross: str = "18.42",
    net: str | None = None,
    result_state: str = "gross_only",
    issues: tuple[str, ...] = (),
) -> EpisodeMoneyView:
    comp = MoneyComponent(known_amount="0", state=MoneyState.COMPLETE)
    return EpisodeMoneyView(
        gross=gross,
        net=net,
        commission=comp,
        funding=comp,
        builder=comp,
        result_state=result_state,
        issues=issues,
    )


def _event(kind: str, facts: dict, trade_ref: str | None = "ref-1") -> UserEvent:
    return UserEvent(
        event_ref=f"evt-{kind}",
        kind=kind,  # type: ignore[arg-type]
        trade_ref=trade_ref,
        occurred_at=1_000,
        recorded_at=2_000,
        facts=facts,
        dedup_key=f"dedup-{kind}",
        notify_eligible=True,
    )


# --- P0-NET-PNL & Seam C: rewrite_closed_card_with_net & non_usdt_cost -------


@pytest.mark.parametrize(
    "result_line",
    [
        "PnL до комиссий: 18,42 USDT",
        "Итог уточняется: начисления ещё сверяются",
        "Итог сделки: 15,00 USDT",
        "Результат уточняется",
    ],
)
def test_seam_c_rewrite_closed_card_strips_all_four_prefixes_and_preserves_order(
    result_line: str,
) -> None:
    stored = "\n".join(
        [
            "Закрыта BTCUSDT · LONG",
            "Средний вход: 62 400",
            "Средний выход: 64 100",
            result_line,
            "В позиции: 2 ч 18 мин",
        ]
    )
    rewritten = rewrite_closed_card_with_net(
        stored,
        _money(net="1234.5600", result_state="net_complete"),
    )
    assert rewritten is not None
    lines = rewritten.splitlines()
    assert lines == [
        "Закрыта BTCUSDT · LONG",
        "Средний вход: 62 400",
        "Средний выход: 64 100",
        "Итог сделки: 1 234,56 USDT",
        "В позиции: 2 ч 18 мин",
    ]
    # Idempotent: calling again never duplicates the net line
    assert (
        rewrite_closed_card_with_net(
            rewritten, _money(net="1234.5600", result_state="net_complete")
        )
        == rewritten
    )


def test_seam_c_rewrite_returns_none_when_unproven_or_empty() -> None:
    card = "Закрыта BTCUSDT · LONG\nPnL до комиссий: 10 USDT"
    assert rewrite_closed_card_with_net(card, None) is None
    assert rewrite_closed_card_with_net(card, _money(net=None, result_state="gross_only")) is None
    assert (
        rewrite_closed_card_with_net(card, _money(net="NaN", result_state="net_complete")) is None
    )
    assert (
        rewrite_closed_card_with_net(
            "PnL до комиссий: 10 USDT", _money(net="9", result_state="net_complete")
        )
        is None
    )


def test_p0_non_usdt_cost_renders_honest_gross_fallback_not_permanent_pending() -> None:
    text = format_user_event(
        _event(
            "POSITION_CLOSED",
            {
                "symbol": "SOLUSDT",
                "side": "LONG",
                "realized_gross": "12.5",
                "duration_ms": 60_000,
            },
        ),
        money=_money(
            gross="12.5",
            net=None,
            result_state="gross_only",
            issues=("non_usdt_cost",),
        ),
    )
    lines = text.splitlines()
    assert "PnL до комиссий: 12,5 USDT" in lines
    assert not any("Итог уточняется" in line for line in lines)


def test_formatter_decimal_guards_non_finite_values() -> None:
    assert _format_decimal(Decimal("NaN")) == "—"
    assert _format_decimal(Decimal("Infinity")) == "—"
    assert _format_decimal(Decimal("-Infinity")) == "—"
    assert _format_decimal("12345.6700") == "12 345.67"


# --- SEC-02 & P1-NOTIF-DB: access_enabled=1, POSITION_CLOSED guard, batch SELECT, lease cadence ---


@pytest.fixture
async def db(tmp_path: Path):
    database = Database(tmp_path / "notif_sec02.sqlite3")
    await database.connect()
    await database.migrate()
    yield database
    await database.close()


async def test_sec02_revoked_user_blocked_in_router_delivery_and_worker(db: Database) -> None:
    await AccountRepo(db).upsert("a1", "follower", "a1", "0x1111")
    users = TelegramUserRepo(db)
    await users.upsert(1, 101, account_id="a1")
    await users.upsert(10, 110, role="ADMIN")
    # Revoke access_enabled=0 while leaving notifications_enabled=1 and blocked_at=NULL!
    await users.set_access_enabled(1, False)
    await users.set_access_enabled(10, False)

    router = NotificationRouter(db, admin_ids=[10], console=lambda _e: asyncio.sleep(0))
    await router.emit(
        NotificationEvent(
            event_key="ev-revoked-owner",
            account_id="a1",
            kind="status",
            severity=NotificationSeverity.CRITICAL,
            text="should not enqueue",
        )
    )
    row_count = await db.fetchone("SELECT COUNT(*) AS n FROM notification_outbox")
    assert row_count is not None and row_count["n"] == 0

    # Delivery commit rechecks access_enabled=1 inside transaction (single deduplicated query)
    await users.set_access_enabled(1, True)
    events = EventRepository(db)
    scope = HistoryScope("a1", "testnet")
    base_ms = int(datetime(2026, 9, 10, tzinfo=UTC).timestamp() * 1000)
    await ensure_user_event_rollout_floor(db, now=datetime(2026, 9, 10, tzinfo=UTC))
    await events.record(
        scope,
        kind="POSITION_CLOSED",
        occurred_at=base_ms + 1_000,
        recorded_at=base_ms + 1_000,
        facts={"symbol": "BTCUSDT", "realized_gross": "5"},
        dedup_key="sec02:delivery",
        trade_ref="ref-sec02",
        notify_eligible=True,
    )
    orig_prepare = router.prepare_user_event_notification

    async def prepare_then_revoke(stored, *, scope=None):
        planned = await orig_prepare(stored, scope=scope)
        await users.set_access_enabled(1, False)
        return planned

    router.prepare_user_event_notification = prepare_then_revoke  # type: ignore[method-assign]
    await recover_user_events_durable(db, router, events, [scope])
    row_count2 = await db.fetchone("SELECT COUNT(*) AS n FROM notification_outbox")
    assert row_count2 is not None and row_count2["n"] == 0

    # Outbox worker fails already-enqueued row if access_enabled was revoked before send
    await NotificationOutboxRepo(db).enqueue(
        "ev-pre-revoked", 1, 101, "status", "INFO", "secret fill", account_id="a1"
    )
    sent: list[tuple[int, str]] = []

    async def sender(chat_id: int, text: str) -> None:
        sent.append((chat_id, text))

    worker = TelegramOutboxWorker(sender=sender, db=db, per_chat_interval=0)
    assert await worker.process_once() is True
    assert sent == []
    outbox_row = await db.fetchone(
        "SELECT status, last_error FROM notification_outbox WHERE event_key='ev-pre-revoked'"
    )
    assert outbox_row is not None
    assert (outbox_row["status"], outbox_row["last_error"]) == ("FAILED", "recipient_disabled")


async def test_p1_router_only_queries_money_for_position_closed(db: Database) -> None:
    await AccountRepo(db).upsert("a1", "follower", "a1", "0x1111")
    await TelegramUserRepo(db).upsert(1, 101, account_id="a1")

    money_calls: list[str] = []

    class SpyMoneyReader:
        async def money_for(self, scope: HistoryScope, trade_ref: str):
            del scope
            money_calls.append(trade_ref)
            return {trade_ref: _money(net="9.5", result_state="net_complete")}

    router = NotificationRouter(
        db,
        console=lambda _e: asyncio.sleep(0),
        money=SpyMoneyReader(),  # type: ignore[arg-type]
    )
    scope = HistoryScope("a1", "testnet")
    for seq, kind in enumerate(
        ("POSITION_OPENED", "POSITION_INCREASED", "POSITION_REDUCED", "PROTECTION_SET"), start=1
    ):
        stored = StoredEvent(
            scope=scope,
            event=_event(kind, {"symbol": "BTCUSDT"}, trade_ref=f"ref-{kind}"),
            seq=seq,
        )
        await router.prepare_user_event_notification(stored, scope=scope)
    assert money_calls == []

    closed = StoredEvent(
        scope=scope,
        event=_event(
            "POSITION_CLOSED", {"symbol": "BTCUSDT", "realized_gross": "10"}, trade_ref="ref-closed"
        ),
        seq=5,
    )
    planned = await router.prepare_user_event_notification(closed, scope=scope)
    assert planned is not None
    assert money_calls == ["ref-closed"]
    assert "Итог сделки: 9,5 USDT" in planned[0].text


async def test_p1_worker_does_not_hammer_recover_expired_on_every_idle_poll(db: Database) -> None:
    outbox = NotificationOutboxRepo(db)
    recover_calls = 0
    orig_recover = outbox.recover_expired

    async def spy_recover(*args, **kwargs):
        nonlocal recover_calls
        recover_calls += 1
        return await orig_recover(*args, **kwargs)

    outbox.recover_expired = spy_recover  # type: ignore[method-assign]
    worker = TelegramOutboxWorker(
        sender=lambda _c, _t: asyncio.sleep(0),
        db=db,
        outbox=outbox,
        concurrency=2,
        poll_interval=0.01,
        lease_recovery_interval=5.0,
        per_chat_interval=0,
    )
    await worker.start()
    try:
        # 2 workers polling every 10ms over 80ms (~16 ticks),
        # yet recover_expired runs only once (on startup).
        await asyncio.sleep(0.08)
        assert recover_calls == 1
    finally:
        await worker.stop(timeout=1.0)
