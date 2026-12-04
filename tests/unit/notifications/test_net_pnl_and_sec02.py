"""Regression tests for P0-NET-PNL (Seam C), SEC-02 notification revocation, and P1-NOTIF-DB."""

from __future__ import annotations

import asyncio
from datetime import UTC, datetime
from decimal import Decimal
from typing import Any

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
    c = MoneyComponent(known_amount="0", state=MoneyState.COMPLETE)
    return EpisodeMoneyView(gross, net, c, c, c, result_state, issues)


def _event(kind: Any, facts: dict[str, Any], trade_ref: str | None = "ref-1") -> UserEvent:
    return UserEvent(f"evt-{kind}", kind, trade_ref, 1_000, 2_000, facts, f"dedup-{kind}", True)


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
    proven = _money(net="1234.5600", result_state="net_complete")
    rewritten = rewrite_closed_card_with_net(stored, proven)
    assert rewritten is not None
    assert rewritten.splitlines() == [
        "Закрыта BTCUSDT · LONG",
        "Средний вход: 62 400",
        "Средний выход: 64 100",
        "Итог сделки: 1 234,56 USDT",
        "В позиции: 2 ч 18 мин",
    ]
    assert rewrite_closed_card_with_net(rewritten, proven) == rewritten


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
            {"symbol": "SOLUSDT", "side": "LONG", "realized_gross": "12.5", "duration_ms": 60_000},
        ),
        money=_money(gross="12.5", net=None, result_state="gross_only", issues=("non_usdt_cost",)),
    )
    lines = text.splitlines()
    assert "PnL до комиссий: 12,5 USDT" in lines and not any(
        "Итог уточняется" in ln for ln in lines
    )


def test_formatter_decimal_guards_non_finite_values() -> None:
    assert _format_decimal(Decimal("NaN")) == "—"
    assert _format_decimal(Decimal("Infinity")) == "—"
    assert _format_decimal(Decimal("-Infinity")) == "—"
    assert _format_decimal("12345.6700") == "12 345.67"


async def test_sec02_revoked_user_blocked_in_router_delivery_and_worker(
    db: Database, monkeypatch: pytest.MonkeyPatch
) -> None:
    await AccountRepo(db).upsert("a1", "follower", "a1", "0x1111")
    users = TelegramUserRepo(db)
    await users.upsert(1, 101, account_id="a1")
    await users.upsert(10, 110, role="ADMIN")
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
    row = await db.fetchone("SELECT COUNT(*) AS n FROM notification_outbox")
    assert row is not None and row["n"] == 0

    await users.set_access_enabled(1, True)
    events, scope = EventRepository(db), HistoryScope("a1", "testnet")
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
    orig = router.prepare_user_event_notification

    async def prepare_then_revoke(stored, *, scope=None):
        planned = await orig(stored, scope=scope)
        await users.set_access_enabled(1, False)
        return planned

    monkeypatch.setattr(router, "prepare_user_event_notification", prepare_then_revoke)
    await recover_user_events_durable(db, router, events, [scope])
    row2 = await db.fetchone("SELECT COUNT(*) AS n FROM notification_outbox")
    assert row2 is not None and row2["n"] == 0

    await NotificationOutboxRepo(db).enqueue(
        "ev-pre-revoked", 1, 101, "status", "INFO", "secret fill", account_id="a1"
    )
    sent: list[tuple[int, str]] = []

    async def sender(cid: int, text: str) -> None:
        sent.append((cid, text))

    assert (
        await TelegramOutboxWorker(sender=sender, db=db, per_chat_interval=0).process_once() is True
    )
    assert sent == []
    outbox_row = await db.fetchone(
        "SELECT status, last_error FROM notification_outbox WHERE event_key='ev-pre-revoked'"
    )
    assert outbox_row is not None and (outbox_row["status"], outbox_row["last_error"]) == (
        "FAILED",
        "recipient_disabled",
    )


async def test_p1_router_only_queries_money_for_position_closed(db: Database) -> None:
    await AccountRepo(db).upsert("a1", "follower", "a1", "0x1111")
    await TelegramUserRepo(db).upsert(1, 101, account_id="a1")
    money_calls: list[str] = []

    class SpyMoneyReader:
        async def money_for(self, _scope: HistoryScope, trade_ref: str):
            money_calls.append(trade_ref)
            return {trade_ref: _money(net="9.5", result_state="net_complete")}

    spy: Any = SpyMoneyReader()
    router = NotificationRouter(db, console=lambda _e: asyncio.sleep(0), money=spy)
    scope = HistoryScope("a1", "testnet")
    for seq, kind in enumerate(
        ("POSITION_OPENED", "POSITION_INCREASED", "POSITION_REDUCED", "PROTECTION_SET"), 1
    ):
        await router.prepare_user_event_notification(
            StoredEvent(scope, _event(kind, {"symbol": "BTCUSDT"}, f"ref-{kind}"), seq), scope=scope
        )
    assert money_calls == []

    closed = StoredEvent(
        scope,
        _event("POSITION_CLOSED", {"symbol": "BTCUSDT", "realized_gross": "10"}, "ref-closed"),
        5,
    )
    planned = await router.prepare_user_event_notification(closed, scope=scope)
    assert planned is not None and money_calls == ["ref-closed"]
    assert "Итог сделки: 9,5 USDT" in planned[0].text


async def test_p1_worker_does_not_hammer_recover_expired_on_every_idle_poll(
    db: Database, monkeypatch: pytest.MonkeyPatch
) -> None:
    outbox, calls = NotificationOutboxRepo(db), 0
    orig = outbox.recover_expired

    async def spy(*a: Any, **kw: Any) -> Any:
        nonlocal calls
        calls += 1
        return await orig(*a, **kw)

    monkeypatch.setattr(outbox, "recover_expired", spy)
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
        await asyncio.sleep(0.08)
        assert calls == 1
    finally:
        await worker.stop(timeout=1.0)
