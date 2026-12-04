"""Durable per-account user-event delivery cursor."""

from __future__ import annotations

import time
from collections.abc import Iterable
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any

from copytradeaster.domain.coercion import as_utc_datetime
from copytradeaster.logging_utils import get_logger
from copytradeaster.storage.database import Database
from copytradeaster.storage.events import EventRepository
from copytradeaster.storage.history import HistoryScope
from copytradeaster.storage.repositories import NotificationOutboxRepo, SettingsRepo

from .router import NotificationRouter

log = get_logger(__name__)
DELIVERY_BATCH_LIMIT = 200
USER_EVENT_DELIVERY_ROLLOUT_FLOOR_KEY = "user_event_delivery_rollout_floor"
_SELECT_SEQ = (
    "SELECT scanned_seq FROM user_event_delivery_state WHERE account_id=? AND environment=?"
)
_UPSERT_SEQ = (
    "INSERT INTO user_event_delivery_state(account_id, environment, scanned_seq, updated_at) "
    "VALUES (?, ?, ?, ?) ON CONFLICT(account_id, environment) DO UPDATE SET "
    "scanned_seq=MAX(user_event_delivery_state.scanned_seq,excluded.scanned_seq), "
    "updated_at=excluded.updated_at"
)
_OUTBOX_INSERT = (
    "INSERT INTO notification_outbox(event_key, telegram_user_id, chat_id, account_id, "
    "kind, severity, text, status, attempts, available_at, lease_until, claimed_by, "
    "last_error, created_at, updated_at, sent_at, trade_ref, action) "
    "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?) "
    "ON CONFLICT(event_key, telegram_user_id) DO NOTHING"
)


@dataclass(slots=True)
class UserEventDeliveryReport:
    recovered: int = 0
    skipped_ineligible: int = 0
    skipped_no_recipient: int = 0
    blocked_unrenderable: int = 0
    budget_exhausted: bool = False


async def load_scanned_seq(db: Database, scope: HistoryScope) -> int:
    """Return the durable scan cursor (0 when the scope has never swept)."""
    if not isinstance(scope, HistoryScope):
        raise ValueError("delivery scope must be a HistoryScope")
    row = await db.fetchone(_SELECT_SEQ, (scope.account_id, scope.environment))
    return 0 if row is None else int(row["scanned_seq"])


async def ensure_user_event_rollout_floor(db: Database, *, now: datetime) -> int:
    """Return the rollout cutoff in ms, recording it once on first enable."""
    settings = SettingsRepo(db)
    current = await settings.get_flag(USER_EVENT_DELIVERY_ROLLOUT_FLOOR_KEY)
    if current is None:
        floor = now.astimezone(UTC) if now.tzinfo is not None else now.replace(tzinfo=UTC)
        await settings.set_flag(USER_EVENT_DELIVERY_ROLLOUT_FLOOR_KEY, floor.isoformat())
        return int(floor.timestamp() * 1000)
    if not isinstance(current, str) or (parsed := as_utc_datetime(current)) is None:
        raise ValueError("invalid user event delivery rollout floor")
    return int(parsed.timestamp() * 1000)


async def recover_user_events_durable(
    db: Database,
    router: NotificationRouter | None,
    events: EventRepository,
    scopes: Iterable[HistoryScope],
    *,
    rollout_floor_ms: int = 0,
    budget: int | None = None,
) -> UserEventDeliveryReport:
    """Sweep owned events to the outbox behind the durable per-scope cursor."""
    if type(rollout_floor_ms) is not int or rollout_floor_ms < 0:
        raise ValueError("delivery rollout floor must be a nonnegative integer")
    if budget is not None and (type(budget) is not int or budget < 0):
        raise ValueError("delivery budget must be a nonnegative integer or None")
    report, remaining = UserEventDeliveryReport(), budget
    for scope in scopes:
        if report.budget_exhausted:
            break
        if not isinstance(scope, HistoryScope):
            continue
        target, scanned = await events.max_seq(scope), await load_scanned_seq(db, scope)
        while scanned < target:
            if remaining is not None and remaining <= 0:
                report.budget_exhausted = True
                break
            lim = (
                DELIVERY_BATCH_LIMIT if remaining is None else min(DELIVERY_BATCH_LIMIT, remaining)
            )
            rows = await events.list_owned(scope, after_seq=scanned, limit=lim)
            if not (batch := [s for s in rows if s.seq <= target]):
                break
            due: list[dict[str, Any]] = []
            last_seq, blocked = scanned, False
            for st in batch:
                if remaining is not None:
                    if remaining <= 0:
                        break
                    remaining -= 1
                rec = st.event
                if not rec.notify_eligible or rec.recorded_at < rollout_floor_ms:
                    report.skipped_ineligible += 1
                elif router is None:
                    report.skipped_no_recipient += 1
                else:
                    try:
                        planned = await router.prepare_user_event_notification(st, scope=scope)
                    except ValueError:
                        log.warning(
                            "blocking unrenderable user event (kind=%s account_id=%s seq=%s)",
                            rec.kind,
                            scope.account_id,
                            st.seq,
                        )
                        report.blocked_unrenderable += 1
                        blocked = True
                        break
                    if planned is None:
                        report.skipped_no_recipient += 1
                    else:
                        due.extend(
                            {**r, "user_event_seq": st.seq}
                            for r in NotificationRouter.plan_outbox_rows(*planned)
                        )
                        report.recovered += 1
                last_seq = st.seq
            if last_seq > scanned:
                await _commit_batch(db, scope, due, last_seq)
                scanned = last_seq
            if blocked:
                break
    return report


async def _commit_batch(
    db: Database, scope: HistoryScope, due_rows: list[dict[str, Any]], last_seq: int
) -> None:
    now_ms = int(time.time() * 1000)
    async with db.transaction() as conn:
        async with conn.execute(_SELECT_SEQ, (scope.account_id, scope.environment)) as cur:
            state = await cur.fetchone()
        committed = int(state["scanned_seq"]) if state is not None else 0
        pending = [r for r in due_rows if int(r["user_event_seq"]) > committed]
        eligible: set[int] = set()
        if pending:
            ids = sorted({int(r["telegram_user_id"]) for r in pending})
            sql = (
                "SELECT telegram_user_id FROM telegram_users WHERE account_id=? "
                "AND access_enabled=1 AND notifications_enabled=1 AND blocked_at IS NULL "
                f"AND telegram_user_id IN ({','.join('?' for _ in ids)})"
            )
            async with conn.execute(sql, (scope.account_id, *ids)) as cur:
                eligible = {int(f["telegram_user_id"]) for f in await cur.fetchall()}
        for row in pending:
            if int(row["telegram_user_id"]) in eligible:
                async with conn.execute(_OUTBOX_INSERT, NotificationOutboxRepo._event_values(row)):
                    pass
        async with conn.execute(
            _UPSERT_SEQ, (scope.account_id, scope.environment, int(last_seq), now_ms)
        ):
            pass
