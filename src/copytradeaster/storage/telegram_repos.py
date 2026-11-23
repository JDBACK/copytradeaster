"""Telegram user ownership, access requests, and notification outbox repositories."""

from __future__ import annotations

import time
from collections.abc import Iterable, Mapping
from datetime import UTC, datetime, timedelta
from typing import Any

from aiosqlite import Row

from copytradeaster.storage.database import Database
from copytradeaster.storage.sql_helpers import (
    OwnershipConflictError,
    _as_iso,
    _conn_execute,
    _conn_fetchall,
    _conn_fetchone,
    _now_iso,
    _require_real_follower,
)


class AccessRequestQueueFullError(RuntimeError):
    """Raised when the global pending access-request queue reaches its cap."""


class TelegramUserRepo:
    """Telegram identity and the single-account ownership relation."""

    def __init__(self, db: Database) -> None:
        self.db = db

    async def upsert(
        self,
        telegram_user_id: int,
        chat_id: int,
        *,
        role: str | None = None,
        account_id: str | None = None,
        notifications_enabled: bool | None = None,
        blocked_at: str | None = None,
        access_enabled: bool | None = None,
    ) -> None:
        now = _now_iso()
        async with self.db.transaction() as conn:
            current = await _conn_fetchone(
                conn,
                "SELECT * FROM telegram_users WHERE telegram_user_id=?",
                (int(telegram_user_id),),
            )
            if role is None:
                role = "USER" if current is None else str(current["role"])
            if role not in {"USER", "ADMIN"}:
                raise ValueError(f"unsupported Telegram role: {role!r}")
            current_account = None if current is None else current["account_id"]
            if current_account is not None and current_account != account_id:
                if account_id is None:
                    account_id = str(current_account)
                else:
                    old_account = await _conn_fetchone(
                        conn,
                        "SELECT enabled FROM accounts WHERE id=?",
                        (current_account,),
                    )
                    if old_account is None or int(old_account["enabled"]):
                        raise OwnershipConflictError(
                            f"Telegram user {telegram_user_id} already owns another account"
                        )

            if account_id is not None:
                await _require_real_follower(conn, account_id)
                owner = await _conn_fetchone(
                    conn,
                    "SELECT telegram_user_id, role FROM telegram_users WHERE account_id=?",
                    (account_id,),
                )
                if owner is not None and int(owner["telegram_user_id"]) != int(telegram_user_id):
                    raise OwnershipConflictError(
                        f"account {account_id!r} already has another Telegram owner"
                    )
                # Administrator authority comes from the configured Telegram
                # ID allow-list, not from an exclusive database role.  The
                # project owner may administer the runtime and own one normal
                # follower account from the same private chat.

            if current is None:
                await _conn_execute(
                    conn,
                    "INSERT INTO telegram_users(telegram_user_id, chat_id, account_id, role, "
                    "notifications_enabled, blocked_at, access_enabled, created_at, updated_at) "
                    "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
                    (
                        int(telegram_user_id),
                        int(chat_id),
                        account_id,
                        role,
                        int(True if notifications_enabled is None else notifications_enabled),
                        blocked_at,
                        int(True if access_enabled is None else access_enabled),
                        now,
                        now,
                    ),
                )
                return

            next_notifications = (
                bool(current["notifications_enabled"])
                if notifications_enabled is None
                else bool(notifications_enabled)
            )
            next_blocked_at = current["blocked_at"] if blocked_at is None else blocked_at
            next_access = (
                bool(current["access_enabled"]) if access_enabled is None else bool(access_enabled)
            )
            await _conn_execute(
                conn,
                "UPDATE telegram_users SET chat_id=?, account_id=?, role=?, "
                "notifications_enabled=?, blocked_at=?, access_enabled=?, updated_at=? "
                "WHERE telegram_user_id=?",
                (
                    int(chat_id),
                    account_id,
                    role,
                    int(next_notifications),
                    next_blocked_at,
                    int(next_access),
                    now,
                    int(telegram_user_id),
                ),
            )

    async def get(self, telegram_user_id: int) -> Row | None:
        return await self.db.fetchone(
            "SELECT * FROM telegram_users WHERE telegram_user_id=?",
            (int(telegram_user_id),),
        )

    async def get_all(self, *, limit: int = 11, offset: int = 0) -> list[Row]:
        """Return a bounded safe admin page ordered by immutable Telegram ID."""
        if isinstance(limit, bool) or not 1 <= int(limit) <= 101:
            raise ValueError("Telegram user page limit must be between 1 and 101")
        if isinstance(offset, bool) or int(offset) < 0:
            raise ValueError("Telegram user page offset must be non-negative")
        return await self.db.fetchall(
            "SELECT telegram_user_id, chat_id, account_id, role, "
            "notifications_enabled, blocked_at, access_enabled, created_at, updated_at "
            "FROM telegram_users ORDER BY telegram_user_id LIMIT ? OFFSET ?",
            (int(limit), int(offset)),
        )

    async def by_account(self, account_id: str) -> Row | None:
        return await self.db.fetchone(
            "SELECT * FROM telegram_users WHERE account_id=?", (account_id,)
        )

    async def set_account(self, telegram_user_id: int, account_id: str | None) -> bool:
        now = _now_iso()
        async with self.db.transaction() as conn:
            current = await _conn_fetchone(
                conn,
                "SELECT account_id, role FROM telegram_users WHERE telegram_user_id=?",
                (int(telegram_user_id),),
            )
            if current is None:
                raise KeyError(f"unknown Telegram user {telegram_user_id!r}")
            if account_id is not None:
                await _require_real_follower(conn, account_id)
                owner = await _conn_fetchone(
                    conn,
                    "SELECT telegram_user_id FROM telegram_users WHERE account_id=?",
                    (account_id,),
                )
                if owner is not None and int(owner["telegram_user_id"]) != int(telegram_user_id):
                    raise OwnershipConflictError(
                        f"account {account_id!r} already has another Telegram owner"
                    )
            if current["account_id"] not in (None, account_id):
                old_account = await _conn_fetchone(
                    conn,
                    "SELECT enabled FROM accounts WHERE id=?",
                    (current["account_id"],),
                )
                if old_account is None or int(old_account["enabled"]):
                    raise OwnershipConflictError(
                        f"Telegram user {telegram_user_id} already owns another account"
                    )
            rowcount, _ = await _conn_execute(
                conn,
                "UPDATE telegram_users SET account_id=?, updated_at=? WHERE telegram_user_id=?",
                (account_id, now, int(telegram_user_id)),
            )
            return rowcount == 1

    async def clear_account(self, telegram_user_id: int, account_id: str | None = None) -> bool:
        now = _now_iso()
        async with self.db.transaction() as conn:
            if account_id is None:
                sql = (
                    "UPDATE telegram_users SET account_id=NULL, updated_at=? "
                    "WHERE telegram_user_id=?"
                )
                params: tuple[Any, ...] = (now, int(telegram_user_id))
            else:
                sql = (
                    "UPDATE telegram_users SET account_id=NULL, updated_at=? "
                    "WHERE telegram_user_id=? AND account_id=?"
                )
                params = (now, int(telegram_user_id), account_id)
            rowcount, _ = await _conn_execute(conn, sql, params)
            return rowcount == 1

    async def set_notifications_enabled(self, telegram_user_id: int, enabled: bool) -> bool:
        now = _now_iso()
        now_ms = int(time.time() * 1000)
        async with self.db.transaction() as conn:
            row = await _conn_fetchone(
                conn,
                "SELECT account_id, notifications_enabled FROM telegram_users "
                "WHERE telegram_user_id=?",
                (int(telegram_user_id),),
            )
            if row is None:
                return False
            if bool(row["notifications_enabled"]) != enabled:
                await _cut_notification_delivery(
                    conn,
                    telegram_user_id=int(telegram_user_id),
                    account_id=row["account_id"],
                    enabled=enabled,
                    now_iso=now,
                    now_ms=now_ms,
                )
            rowcount, _ = await _conn_execute(
                conn,
                "UPDATE telegram_users SET notifications_enabled=?, updated_at=?, "
                "blocked_at=? WHERE telegram_user_id=?",
                (int(enabled), now, None if enabled else now, int(telegram_user_id)),
            )
            return rowcount == 1

    async def set_blocked(self, telegram_user_id: int, blocked: bool) -> bool:
        """Atomically block or unblock interactive access and notifications.

        ``blocked=True`` revokes ``access_enabled=0`` AND disables
        notifications (``notifications_enabled=0``, ``blocked_at=now``),
        cancelling pending outbox rows in the same transaction.
        ``blocked=False`` restores both flags and clears ``blocked_at``.
        """
        now = _now_iso()
        now_ms = int(time.time() * 1000)
        enabled = not blocked
        async with self.db.transaction() as conn:
            row = await _conn_fetchone(
                conn,
                "SELECT account_id, notifications_enabled, access_enabled, blocked_at "
                "FROM telegram_users WHERE telegram_user_id=?",
                (int(telegram_user_id),),
            )
            if row is None:
                return False
            if bool(row["notifications_enabled"]) != enabled:
                await _cut_notification_delivery(
                    conn,
                    telegram_user_id=int(telegram_user_id),
                    account_id=row["account_id"],
                    enabled=enabled,
                    now_iso=now,
                    now_ms=now_ms,
                )
            elif blocked:
                await _conn_execute(
                    conn,
                    "UPDATE notification_outbox SET status='FAILED', "
                    "last_error='recipient_disabled',updated_at=? "
                    "WHERE telegram_user_id=? AND status='PENDING'",
                    (now, int(telegram_user_id)),
                )
            next_blocked_at = (row["blocked_at"] or now) if blocked else None
            rowcount, _ = await _conn_execute(
                conn,
                "UPDATE telegram_users SET access_enabled=?, notifications_enabled=?, "
                "blocked_at=?, updated_at=? WHERE telegram_user_id=?",
                (int(enabled), int(enabled), next_blocked_at, now, int(telegram_user_id)),
            )
            return rowcount == 1

    async def set_access_enabled(self, telegram_user_id: int, enabled: bool) -> bool:
        """Grant or revoke interactive Bot/MiniApp access; fail pending pushes on revoke."""
        now = _now_iso()
        async with self.db.transaction() as conn:
            rowcount, _ = await _conn_execute(
                conn,
                "UPDATE telegram_users SET access_enabled=?, updated_at=? WHERE telegram_user_id=?",
                (int(enabled), now, int(telegram_user_id)),
            )
            if rowcount == 1 and not enabled:
                await _conn_execute(
                    conn,
                    "UPDATE notification_outbox SET status='FAILED', "
                    "last_error='recipient_revoked',updated_at=? "
                    "WHERE telegram_user_id=? AND status='PENDING'",
                    (now, int(telegram_user_id)),
                )
            return rowcount == 1

    async def disable_notifications(self, telegram_user_id: int) -> bool:
        """Disable one recipient after a terminal Telegram 403."""
        now = _now_iso()
        rowcount, _ = await self.db.execute_write(
            "UPDATE telegram_users SET notifications_enabled=0, "
            "blocked_at=COALESCE(blocked_at, ?), updated_at=? "
            "WHERE telegram_user_id=?",
            (now, now, int(telegram_user_id)),
        )
        return rowcount == 1

    async def notification_recipients(
        self,
        *,
        telegram_user_ids: Iterable[int] | None = None,
        role: str | None = None,
    ) -> list[Row]:
        """Return currently deliverable chat destinations."""
        clauses = ["access_enabled=1", "notifications_enabled=1", "blocked_at IS NULL"]
        params: list[Any] = []
        if role is not None:
            clauses.append("role=?")
            params.append(role)
        if telegram_user_ids is not None:
            ids = [int(value) for value in telegram_user_ids]
            if not ids:
                return []
            placeholders = ",".join("?" for _ in ids)
            clauses.append(f"telegram_user_id IN ({placeholders})")
            params.extend(ids)
        return await self.db.fetchall(
            "SELECT * FROM telegram_users WHERE " + " AND ".join(clauses) + " "
            "ORDER BY telegram_user_id",
            tuple(params),
        )


async def _cut_notification_delivery(
    conn: Any,
    *,
    telegram_user_id: int,
    account_id: object,
    enabled: bool,
    now_iso: str,
    now_ms: int,
) -> None:
    # Cut the published history at the same commit as the toggle.
    # A sweep admitted before this boundary cannot replay muted rows.
    await _conn_execute(
        conn,
        "INSERT INTO user_event_delivery_state "
        "(account_id,environment,scanned_seq,updated_at) "
        "SELECT account_id,environment,MAX(seq),? FROM user_activity_events "
        "WHERE account_id=? AND EXISTS (SELECT 1 FROM app_state "
        "WHERE key='user_event_delivery_rollout_floor') "
        "GROUP BY account_id,environment "
        "ON CONFLICT(account_id,environment) DO UPDATE SET "
        "scanned_seq=MAX(user_event_delivery_state.scanned_seq,excluded.scanned_seq),"
        "updated_at=excluded.updated_at",
        (now_ms, account_id),
    )
    if not enabled:
        await _conn_execute(
            conn,
            "UPDATE notification_outbox SET status='FAILED', "
            "last_error='recipient_disabled',updated_at=? "
            "WHERE telegram_user_id=? AND status='PENDING'",
            (now_iso, telegram_user_id),
        )


class TelegramAccessRequestRepo:
    """Durable, auditable Telegram menu-access requests."""

    def __init__(self, db: Database) -> None:
        self.db = db

    async def get(self, request_id: int) -> Row | None:
        return await self.db.fetchone(
            "SELECT * FROM telegram_access_requests WHERE id=?",
            (int(request_id),),
        )

    async def latest_for_user(self, telegram_user_id: int) -> Row | None:
        return await self.db.fetchone(
            "SELECT * FROM telegram_access_requests WHERE telegram_user_id=? "
            "ORDER BY id DESC LIMIT 1",
            (int(telegram_user_id),),
        )

    async def create_pending(
        self,
        telegram_user_id: int,
        chat_id: int,
        *,
        username: str | None,
        display_name: str | None,
        max_pending: int | None = None,
    ) -> Row:
        """Create one pending request, or return the already-pending request.

        ``create_pending_result`` also exposes whether this call performed the
        insert.  Keep this small compatibility wrapper for callers that only
        need the durable row.
        """
        row, _ = await self.create_pending_result(
            telegram_user_id,
            chat_id,
            username=username,
            display_name=display_name,
            max_pending=max_pending,
        )
        return row

    async def create_pending_result(
        self,
        telegram_user_id: int,
        chat_id: int,
        *,
        username: str | None,
        display_name: str | None,
        max_pending: int | None = None,
    ) -> tuple[Row, bool]:
        """Insert one pending request and report whether this call won.

        The decision is made inside the same ``BEGIN IMMEDIATE`` transaction
        as the uniqueness check (and optional global pending cap).  This lets
        the Telegram boundary suppress a duplicate direct admin card without
        relying on process-local FSM isolation.
        """
        now = _now_iso()
        async with self.db.transaction() as conn:
            current = await _conn_fetchone(
                conn,
                "SELECT * FROM telegram_access_requests "
                "WHERE telegram_user_id=? AND status='PENDING' ORDER BY id DESC LIMIT 1",
                (int(telegram_user_id),),
            )
            if current is not None:
                return current, False
            if max_pending is not None:
                count_row = await _conn_fetchone(
                    conn,
                    "SELECT COUNT(*) AS count FROM telegram_access_requests WHERE status='PENDING'",
                )
                pending_total = 0 if count_row is None else int(count_row["count"])
                if pending_total >= int(max_pending):
                    raise AccessRequestQueueFullError("pending access request queue is full")
            _, request_id = await _conn_execute(
                conn,
                "INSERT INTO telegram_access_requests(telegram_user_id, chat_id, username, "
                "display_name, status, requested_at) VALUES (?, ?, ?, ?, 'PENDING', ?)",
                (
                    int(telegram_user_id),
                    int(chat_id),
                    username,
                    display_name,
                    now,
                ),
            )
            if request_id is None:
                raise RuntimeError("access request insert did not return an ID")
            created = await _conn_fetchone(
                conn,
                "SELECT * FROM telegram_access_requests WHERE id=?",
                (int(request_id),),
            )
            if created is None:
                raise RuntimeError("access request disappeared after insert")
            return created, True

    async def pending(self, *, limit: int = 11, offset: int = 0) -> list[Row]:
        if isinstance(limit, bool) or not 1 <= int(limit) <= 101:
            raise ValueError("access request page limit must be between 1 and 101")
        if isinstance(offset, bool) or int(offset) < 0:
            raise ValueError("access request page offset must be non-negative")
        return await self.db.fetchall(
            "SELECT * FROM telegram_access_requests WHERE status='PENDING' "
            "ORDER BY id LIMIT ? OFFSET ?",
            (int(limit), int(offset)),
        )

    async def pending_count(self) -> int:
        row = await self.db.fetchone(
            "SELECT COUNT(*) AS count FROM telegram_access_requests WHERE status='PENDING'"
        )
        return 0 if row is None else int(row["count"])

    async def decide(
        self, request_id: int, admin_user_id: int, *, approve: bool
    ) -> tuple[Row, bool]:
        """Resolve a request once; approval and menu-access grant are atomic."""
        now = _now_iso()
        async with self.db.transaction() as conn:
            request = await _conn_fetchone(
                conn,
                "SELECT * FROM telegram_access_requests WHERE id=?",
                (int(request_id),),
            )
            if request is None:
                raise KeyError(f"unknown Telegram access request {request_id!r}")
            if str(request["status"]) != "PENDING":
                return request, False

            if approve:
                target = int(request["telegram_user_id"])
                chat_id = int(request["chat_id"])
                current_user = await _conn_fetchone(
                    conn,
                    "SELECT * FROM telegram_users WHERE telegram_user_id=?",
                    (target,),
                )
                chat_owner = await _conn_fetchone(
                    conn,
                    "SELECT telegram_user_id FROM telegram_users WHERE chat_id=?",
                    (chat_id,),
                )
                if chat_owner is not None and int(chat_owner["telegram_user_id"]) != target:
                    raise OwnershipConflictError("private Telegram chat already has another owner")
                if current_user is None:
                    await _conn_execute(
                        conn,
                        "INSERT INTO telegram_users(telegram_user_id, chat_id, account_id, role, "
                        "notifications_enabled, blocked_at, access_enabled, created_at, "
                        "updated_at) "
                        "VALUES (?, ?, NULL, 'USER', 1, NULL, 1, ?, ?)",
                        (target, chat_id, now, now),
                    )
                else:
                    if int(current_user["chat_id"]) != chat_id:
                        raise OwnershipConflictError(
                            "Telegram access request does not match the stored private chat"
                        )
                    await _conn_execute(
                        conn,
                        "UPDATE telegram_users SET access_enabled=1, updated_at=? "
                        "WHERE telegram_user_id=?",
                        (now, target),
                    )

            status = "APPROVED" if approve else "REJECTED"
            await _conn_execute(
                conn,
                "UPDATE telegram_access_requests SET status=?, decided_at=?, decided_by=? "
                "WHERE id=? AND status='PENDING'",
                (status, now, int(admin_user_id), int(request_id)),
            )
            decided = await _conn_fetchone(
                conn,
                "SELECT * FROM telegram_access_requests WHERE id=?",
                (int(request_id),),
            )
            if decided is None:
                raise RuntimeError("access request disappeared after decision")
            return decided, True


class NotificationOutboxRepo:
    """Atomic enqueue and worker lease/retry primitives for Telegram events."""

    _SELECT_COLUMNS = "SELECT * FROM notification_outbox"

    def __init__(self, db: Database) -> None:
        self.db = db

    @staticmethod
    def _event_values(event: Mapping[str, Any]) -> tuple[Any, ...]:
        required = ("event_key", "telegram_user_id", "chat_id", "kind", "severity", "text")
        missing = [key for key in required if key not in event]
        if missing:
            raise ValueError(f"missing outbox fields: {', '.join(missing)}")
        severity = str(event["severity"])
        if severity not in {"INFO", "WARN", "CRITICAL"}:
            raise ValueError(f"unsupported outbox severity: {severity!r}")
        return (
            str(event["event_key"]),
            int(event["telegram_user_id"]),
            int(event["chat_id"]),
            None if event.get("account_id") is None else str(event["account_id"]),
            str(event["kind"]),
            severity,
            str(event["text"]),
            str(event.get("status", "PENDING")),
            int(event.get("attempts", 0)),
            _as_iso(event.get("available_at")),
            None if event.get("lease_until") is None else _as_iso(event["lease_until"]),
            event.get("claimed_by"),
            event.get("last_error"),
            _as_iso(event.get("created_at")),
            _as_iso(event.get("updated_at")),
            None if event.get("sent_at") is None else _as_iso(event["sent_at"]),
            None if event.get("trade_ref") is None else str(event["trade_ref"]),
            None if event.get("action") is None else str(event["action"]),
        )

    async def enqueue(
        self,
        event_key: str,
        telegram_user_id: int,
        chat_id: int,
        kind: str,
        severity: str,
        text: str,
        account_id: str | None = None,
        available_at: datetime | str | None = None,
        trade_ref: str | None = None,
        action: str | None = None,
    ) -> int:
        event = {
            "event_key": event_key,
            "telegram_user_id": telegram_user_id,
            "chat_id": chat_id,
            "account_id": account_id,
            "kind": kind,
            "severity": severity,
            "text": text,
            "available_at": available_at,
            "trade_ref": trade_ref,
            "action": action,
        }
        values = self._event_values(event)
        async with self.db.transaction() as conn:
            await _conn_execute(
                conn,
                "INSERT INTO notification_outbox(event_key, telegram_user_id, chat_id, account_id, "
                "kind, severity, text, status, attempts, available_at, lease_until, claimed_by, "
                "last_error, created_at, updated_at, sent_at, trade_ref, action) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?) "
                "ON CONFLICT(event_key, telegram_user_id) DO NOTHING",
                values,
            )
            row = await _conn_fetchone(
                conn,
                "SELECT id FROM notification_outbox WHERE event_key=? AND telegram_user_id=?",
                (event_key, int(telegram_user_id)),
            )
            if row is None:
                raise RuntimeError("outbox enqueue did not return a row")
            return int(row["id"])

    async def enqueue_many(self, events: Iterable[Mapping[str, Any]]) -> list[int]:
        event_list = list(events)
        if not event_list:
            return []
        async with self.db.transaction() as conn:
            ids: list[int] = []
            for event in event_list:
                values = self._event_values(event)
                await _conn_execute(
                    conn,
                    "INSERT INTO notification_outbox(event_key, telegram_user_id, chat_id, "
                    "account_id, "
                    "kind, severity, text, status, attempts, available_at, lease_until, "
                    "claimed_by, "
                    "last_error, created_at, updated_at, sent_at, trade_ref, action) "
                    "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?) "
                    "ON CONFLICT(event_key, telegram_user_id) DO NOTHING",
                    values,
                )
                row = await _conn_fetchone(
                    conn,
                    "SELECT id FROM notification_outbox WHERE event_key=? AND telegram_user_id=?",
                    (values[0], values[1]),
                )
                if row is None:
                    raise RuntimeError("outbox enqueue did not return a row")
                ids.append(int(row["id"]))
            return ids

    async def get(self, row_id: int) -> Row | None:
        return await self.db.fetchone(f"{self._SELECT_COLUMNS} WHERE id=?", (int(row_id),))

    async def has_event(self, event_key: str) -> bool:
        row = await self.db.fetchone(
            "SELECT 1 FROM notification_outbox WHERE event_key=? LIMIT 1",
            (event_key,),
        )
        return row is not None

    async def counts(self) -> dict[str, int]:
        rows = await self.db.fetchall(
            "SELECT status, COUNT(*) AS count FROM notification_outbox GROUP BY status"
        )
        counts = {status: 0 for status in ("PENDING", "SENDING", "SENT", "FAILED")}
        for row in rows:
            counts[str(row["status"])] = int(row["count"])
        counts["TOTAL"] = sum(counts.values())
        return counts

    async def counts_for_user(self, telegram_user_id: int) -> dict[str, int | str | None]:
        """Return status counts and last delivery time without message content."""
        rows = await self.db.fetchall(
            "SELECT status, COUNT(*) AS count, MAX(sent_at) AS last_sent_at "
            "FROM notification_outbox WHERE telegram_user_id=? GROUP BY status",
            (int(telegram_user_id),),
        )
        summary: dict[str, int | str | None] = {
            status: 0 for status in ("PENDING", "SENDING", "SENT", "FAILED")
        }
        summary["last_sent_at"] = None
        for row in rows:
            status = str(row["status"])
            summary[status] = int(row["count"])
            if status == "SENT":
                summary["last_sent_at"] = row["last_sent_at"]
        summary["TOTAL"] = sum(
            int(summary[status]) for status in ("PENDING", "SENDING", "SENT", "FAILED")
        )
        return summary

    async def recover_expired(self, now: datetime | str | None = None) -> int:
        now_iso = _as_iso(now)
        async with self.db.transaction() as conn:
            rowcount, _ = await _conn_execute(
                conn,
                "UPDATE notification_outbox SET status='PENDING', lease_until=NULL, "
                "claimed_by=NULL, available_at=?, updated_at=? "
                "WHERE status='SENDING' AND lease_until IS NOT NULL AND lease_until<=?",
                (now_iso, now_iso, now_iso),
            )
            return rowcount

    async def prune_terminal(
        self,
        *,
        before: datetime | str,
        statuses: tuple[str, ...] = ("SENT", "FAILED"),
        limit: int = 1000,
    ) -> int:
        """Delete terminal outbox rows older than ``before``, bounded.

        Retention rule (S1.6 decision): terminal delivery rows are
        operational ballast, not user history — the facts live in
        ``user_activity_events`` forever, the outbox only proves delivery.
        PENDING/SENDING rows are never pruned here. ``before`` is required
        so no call can silently wipe recent deliveries.
        """
        clean = tuple(s for s in statuses if s in ("SENT", "FAILED"))
        if not clean:
            raise ValueError("prune statuses must be SENT and/or FAILED")
        if type(limit) is not int or limit <= 0:
            raise ValueError("prune limit must be a positive integer")
        before_iso = _as_iso(before)
        placeholders = ",".join("?" * len(clean))
        async with self.db.transaction() as conn:
            rowcount, _ = await _conn_execute(
                conn,
                "DELETE FROM notification_outbox WHERE id IN ("
                "SELECT id FROM notification_outbox "
                f"WHERE status IN ({placeholders}) AND updated_at<? "
                "ORDER BY id LIMIT ?) ",
                (*clean, before_iso, limit),
            )
            return rowcount

    async def claim(
        self,
        worker_id: str,
        *,
        limit: int = 1,
        now: datetime | str | None = None,
        lease_seconds: int = 30,
    ) -> list[Row]:
        if not worker_id:
            raise ValueError("worker_id must not be empty")
        if limit <= 0:
            return []
        if lease_seconds <= 0:
            raise ValueError("lease_seconds must be positive")
        if now is None:
            now_dt = datetime.now(UTC)
        else:
            now_dt = datetime.fromisoformat(str(now))
            now_dt = now_dt.replace(tzinfo=UTC) if now_dt.tzinfo is None else now_dt.astimezone(UTC)
        now_iso = now_dt.isoformat()
        lease_until = (now_dt + timedelta(seconds=lease_seconds)).isoformat()
        async with self.db.transaction() as conn:
            await _conn_execute(
                conn,
                "UPDATE notification_outbox SET status='PENDING', lease_until=NULL, "
                "claimed_by=NULL, available_at=?, updated_at=? "
                "WHERE status='SENDING' AND lease_until IS NOT NULL AND lease_until<=?",
                (now_iso, now_iso, now_iso),
            )
            rows = await _conn_fetchall(
                conn,
                "SELECT id FROM notification_outbox WHERE status='PENDING' "
                "AND available_at<=? ORDER BY id LIMIT ?",
                (now_iso, int(limit)),
            )
            ids = [int(row["id"]) for row in rows]
            if not ids:
                return []
            for row_id in ids:
                await _conn_execute(
                    conn,
                    "UPDATE notification_outbox SET status='SENDING', attempts=attempts+1, "
                    "lease_until=?, claimed_by=?, updated_at=? "
                    "WHERE id=? AND status='PENDING' AND available_at<=?",
                    (lease_until, worker_id, now_iso, row_id, now_iso),
                )
            placeholders = ",".join("?" for _ in ids)
            return await _conn_fetchall(
                conn,
                f"{self._SELECT_COLUMNS} WHERE id IN ({placeholders}) ORDER BY id",
                tuple(ids),
            )

    async def claim_one(
        self,
        worker_id: str,
        *,
        now: datetime | str | None = None,
        lease_seconds: int = 30,
    ) -> Row | None:
        rows = await self.claim(
            worker_id,
            limit=1,
            now=now,
            lease_seconds=lease_seconds,
        )
        return rows[0] if rows else None

    async def mark_sent(self, row_id: int, worker_id: str | None = None) -> bool:
        now = _now_iso()
        sql = (
            "UPDATE notification_outbox SET status='SENT', sent_at=?, lease_until=NULL, "
            "claimed_by=NULL, updated_at=? WHERE id=? AND status='SENDING'"
        )
        params: tuple[Any, ...] = (now, now, int(row_id))
        if worker_id is not None:
            sql += " AND claimed_by=?"
            params += (worker_id,)
        rowcount, _ = await self.db.execute_write(sql, params)
        return rowcount == 1

    async def update_text(self, row_id: int, text: str) -> None:
        """Persist the text that was actually delivered for one row.

        The card is rendered again at send time (costs proven after the enqueue
        must still reach the message), so the durable log has to keep what the
        recipient really received rather than the earlier rendering.
        """
        now = _now_iso()
        await self.db.execute_write(
            "UPDATE notification_outbox SET text=?, updated_at=? WHERE id=?",
            (str(text), now, int(row_id)),
        )

    async def retry(
        self,
        row_id: int,
        error: str,
        *,
        available_at: datetime | str | None = None,
        max_attempts: int = 3,
        worker_id: str | None = None,
    ) -> bool:
        if max_attempts <= 0:
            raise ValueError("max_attempts must be positive")
        now = _now_iso()
        next_at = _as_iso(available_at)
        async with self.db.transaction() as conn:
            row = await _conn_fetchone(
                conn,
                "SELECT attempts, status, claimed_by FROM notification_outbox WHERE id=?",
                (int(row_id),),
            )
            if row is None or row["status"] != "SENDING":
                return False
            if worker_id is not None and row["claimed_by"] != worker_id:
                return False
            terminal = int(row["attempts"]) >= max_attempts
            if terminal:
                sql = (
                    "UPDATE notification_outbox SET status='FAILED', last_error=?, "
                    "lease_until=NULL, claimed_by=NULL, updated_at=? "
                    "WHERE id=? AND status='SENDING'"
                )
                params: tuple[Any, ...] = (str(error), now, int(row_id))
            else:
                sql = (
                    "UPDATE notification_outbox SET status='PENDING', available_at=?, "
                    "last_error=?, lease_until=NULL, claimed_by=NULL, updated_at=? "
                    "WHERE id=? AND status='SENDING'"
                )
                params = (next_at, str(error), now, int(row_id))
            rowcount, _ = await _conn_execute(conn, sql, params)
            return rowcount == 1

    async def fail(self, row_id: int, error: str, worker_id: str | None = None) -> bool:
        now = _now_iso()
        sql = (
            "UPDATE notification_outbox SET status='FAILED', last_error=?, lease_until=NULL, "
            "claimed_by=NULL, updated_at=? WHERE id=? AND status='SENDING'"
        )
        params: tuple[Any, ...] = (str(error), now, int(row_id))
        if worker_id is not None:
            sql += " AND claimed_by=?"
            params += (worker_id,)
        rowcount, _ = await self.db.execute_write(sql, params)
        return rowcount == 1

    async def cancel_pending_for_account(
        self, account_id: str, *, reason: str = "account_disconnected"
    ) -> int:
        """Fail all queued notifications for a disconnected account (SEC-02)."""
        now = _now_iso()
        rowcount, _ = await self.db.execute_write(
            "UPDATE notification_outbox SET status='FAILED', last_error=?, "
            "lease_until=NULL, claimed_by=NULL, updated_at=? "
            "WHERE account_id=? AND status='PENDING'",
            (str(reason), now, str(account_id)),
        )
        return rowcount

    async def pending(self, limit: int = 100) -> list[Row]:
        return await self.db.fetchall(
            f"{self._SELECT_COLUMNS} WHERE status='PENDING' ORDER BY available_at, id LIMIT ?",
            (int(limit),),
        )


__all__ = [
    "AccessRequestQueueFullError",
    "NotificationOutboxRepo",
    "TelegramAccessRequestRepo",
    "TelegramUserRepo",
]
