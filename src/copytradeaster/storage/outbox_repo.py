"""Notification outbox repository with atomic leasing, retry, and retention pruning."""

from __future__ import annotations

from collections.abc import Iterable, Mapping
from datetime import UTC, datetime, timedelta
from typing import Any

from aiosqlite import Row

from copytradeaster.domain.coercion import as_utc_datetime
from copytradeaster.storage import sql_helpers as _sh

_STATUSES = ("PENDING", "SENDING", "SENT", "FAILED")
_REQ_FIELDS = ("event_key", "telegram_user_id", "chat_id", "kind", "severity", "text")
_CLEAR_LEASE = "lease_until=NULL, claimed_by=NULL, updated_at=?"
_INSERT_OUTBOX = (
    "INSERT INTO notification_outbox(event_key, telegram_user_id, chat_id, account_id,"
    " kind, severity, text, status, attempts, available_at, lease_until, claimed_by,"
    " last_error, created_at, updated_at, sent_at, trade_ref, action)"
    f" VALUES ({_sh.marks(18)}) ON CONFLICT(event_key, telegram_user_id) DO NOTHING"
)


class NotificationOutboxRepo(_sh.Repo):
    @staticmethod
    async def _recover_expired_conn(conn: Any, now_iso: str) -> int:
        sql = (
            f"UPDATE notification_outbox SET status='PENDING', available_at=?, {_CLEAR_LEASE}"
            " WHERE status='SENDING' AND lease_until IS NOT NULL AND lease_until<=?"
        )
        rc, _ = await _sh.conn_run(conn, sql, (now_iso, now_iso, now_iso))
        return rc

    @staticmethod
    def _event_values(e: Mapping[str, Any]) -> tuple[Any, ...]:
        missing = [k for k in _REQ_FIELDS if k not in e]
        _sh.ensure(not missing, f"missing outbox fields: {', '.join(missing)}")
        sev = str(e["severity"])
        _sh.ensure(sev in {"INFO", "WARN", "CRITICAL"}, f"unsupported outbox severity: {sev!r}")

        def _opt(key: str, fn: Any) -> Any:
            return None if e.get(key) is None else fn(e[key])

        aid, st = _opt("account_id", str), str(e.get("status", "PENDING"))
        head = (str(e["event_key"]), int(e["telegram_user_id"]), int(e["chat_id"]), aid)
        mid = (str(e["kind"]), sev, str(e["text"]), st, int(e.get("attempts", 0)))
        lease = (
            _sh.as_iso(e.get("available_at")),
            _opt("lease_until", _sh.as_iso),
            e.get("claimed_by"),
        )
        ts = (e.get("last_error"), _sh.as_iso(e.get("created_at")), _sh.as_iso(e.get("updated_at")))
        tail = (_opt("sent_at", _sh.as_iso), _opt("trade_ref", str), _opt("action", str))
        return (*head, *mid, *lease, *ts, *tail)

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
        ev = {k: v for k, v in locals().items() if k != "self"}
        return (await self.enqueue_many([ev]))[0]

    async def enqueue_many(self, events: Iterable[Mapping[str, Any]]) -> list[int]:
        items = list(events)
        if not items:
            return []
        sel = "SELECT id FROM notification_outbox WHERE event_key=? AND telegram_user_id=?"
        async with self.db.transaction() as conn:
            ids: list[int] = []
            for event in items:
                vals = self._event_values(event)
                await _sh.conn_run(conn, _INSERT_OUTBOX, vals)
                row = await _sh.conn_one(conn, sel, (vals[0], vals[1]))
                if row is None:
                    raise RuntimeError("outbox enqueue did not return a row")
                ids.append(int(row["id"]))
            return ids

    async def get(self, row_id: int) -> Row | None:
        return await self._one("SELECT * FROM notification_outbox WHERE id=?", (int(row_id),))

    async def has_event(self, event_key: str) -> bool:
        sql = "SELECT 1 FROM notification_outbox WHERE event_key=? LIMIT 1"
        return await self._one(sql, (event_key,)) is not None

    async def counts(self) -> dict[str, int]:
        rows = await self._all(
            "SELECT status, COUNT(*) AS count FROM notification_outbox GROUP BY status"
        )
        out = {**dict.fromkeys(_STATUSES, 0), **{str(r["status"]): int(r["count"]) for r in rows}}
        return {**out, "TOTAL": sum(out.values())}

    async def counts_for_user(self, telegram_user_id: int) -> dict[str, int | str | None]:
        sql = (
            "SELECT status, COUNT(*) AS count, MAX(sent_at) AS last_sent_at"
            " FROM notification_outbox WHERE telegram_user_id=? GROUP BY status"
        )
        out: dict[str, int | str | None] = {**dict.fromkeys(_STATUSES, 0), "last_sent_at": None}
        for r in await self._all(sql, (int(telegram_user_id),)):
            st = str(r["status"])
            out[st] = int(r["count"])
            if st == "SENT":
                out["last_sent_at"] = r["last_sent_at"]
        return {**out, "TOTAL": sum(int(out[s]) for s in _STATUSES)}

    async def recover_expired(self, now: datetime | str | None = None) -> int:
        async with self.db.transaction() as conn:
            return await self._recover_expired_conn(conn, _sh.as_iso(now))

    async def prune_terminal(
        self,
        *,
        before: datetime | str,
        statuses: tuple[str, ...] = ("SENT", "FAILED"),
        limit: int = 1000,
    ) -> int:
        clean = tuple(s for s in statuses if s in ("SENT", "FAILED"))
        _sh.ensure(clean, "prune statuses must be SENT and/or FAILED")
        _sh.ensure(type(limit) is int and limit > 0, "prune limit must be a positive integer")
        sql = (
            "DELETE FROM notification_outbox WHERE id IN (SELECT id FROM notification_outbox"
            f" WHERE status IN ({_sh.marks(len(clean))}) AND updated_at<? ORDER BY id LIMIT ?)"
        )
        async with self.db.transaction() as conn:
            rc, _ = await _sh.conn_run(conn, sql, (*clean, _sh.as_iso(before), limit))
            return rc

    async def claim(
        self,
        worker_id: str,
        *,
        limit: int = 1,
        now: datetime | str | None = None,
        lease_seconds: int = 30,
    ) -> list[Row]:
        _sh.ensure(worker_id, "worker_id must not be empty")
        if limit <= 0:
            return []
        _sh.ensure(lease_seconds > 0, "lease_seconds must be positive")
        now_dt = datetime.now(UTC) if now is None else as_utc_datetime(now)
        _sh.ensure(now_dt is not None, f"invalid timestamp: {now!r}")
        now_iso = now_dt.isoformat()
        lease_until = (now_dt + timedelta(seconds=lease_seconds)).isoformat()
        sel = (
            "SELECT id FROM notification_outbox WHERE status='PENDING'"
            " AND available_at<=? ORDER BY id LIMIT ?"
        )
        async with self.db.transaction() as conn:
            await self._recover_expired_conn(conn, now_iso)
            ids = [int(r["id"]) for r in await _sh.conn_all(conn, sel, (now_iso, int(limit)))]
            if not ids:
                return []
            marks = _sh.marks(len(ids))
            upd = (
                "UPDATE notification_outbox SET status='SENDING', attempts=attempts+1,"
                " lease_until=?, claimed_by=?, updated_at=?"
                f" WHERE id IN ({marks}) AND status='PENDING' AND available_at<=?"
            )
            await _sh.conn_run(conn, upd, (lease_until, worker_id, now_iso, *ids, now_iso))
            out_sql = f"SELECT * FROM notification_outbox WHERE id IN ({marks}) ORDER BY id"
            return await _sh.conn_all(conn, out_sql, tuple(ids))

    async def claim_one(
        self, worker_id: str, *, now: datetime | str | None = None, lease_seconds: int = 30
    ) -> Row | None:
        rows = await self.claim(worker_id, limit=1, now=now, lease_seconds=lease_seconds)
        return rows[0] if rows else None

    async def _finish_sending(
        self, set_clause: str, params: tuple[Any, ...], row_id: int, worker_id: str | None
    ) -> bool:
        extra, tail = (" AND claimed_by=?", (worker_id,)) if worker_id is not None else ("", ())
        sql = f"UPDATE notification_outbox SET {set_clause} WHERE id=? AND status='SENDING'{extra}"
        rc, _ = await self._exec(sql, (*params, int(row_id), *tail))
        return rc == 1

    async def mark_sent(self, row_id: int, worker_id: str | None = None) -> bool:
        now = _sh.now_iso()
        clause = f"status='SENT', sent_at=?, {_CLEAR_LEASE}"
        return await self._finish_sending(clause, (now, now), row_id, worker_id)

    async def update_text(self, row_id: int, text: str) -> None:
        sql = "UPDATE notification_outbox SET text=?, updated_at=? WHERE id=?"
        await self._exec(sql, (str(text), _sh.now_iso(), int(row_id)))

    async def retry(
        self,
        row_id: int,
        error: str,
        *,
        available_at: datetime | str | None = None,
        max_attempts: int = 3,
        worker_id: str | None = None,
    ) -> bool:
        _sh.ensure(max_attempts > 0, "max_attempts must be positive")
        now, next_at, rid = _sh.now_iso(), _sh.as_iso(available_at), int(row_id)
        async with self.db.transaction() as conn:
            sel = "SELECT attempts, status, claimed_by FROM notification_outbox WHERE id=?"
            row = await _sh.conn_one(conn, sel, (rid,))
            wrong = worker_id is not None and row is not None and row["claimed_by"] != worker_id
            if row is None or row["status"] != "SENDING" or wrong:
                return False
            terminal = int(row["attempts"]) >= max_attempts
            avail, status = ("", "FAILED") if terminal else ("available_at=?, ", "PENDING")
            lead = () if terminal else (next_at,)
            upd = (
                f"UPDATE notification_outbox SET status='{status}', {avail}last_error=?,"
                f" {_CLEAR_LEASE} WHERE id=? AND status='SENDING'"
            )
            rc, _ = await _sh.conn_run(conn, upd, (*lead, str(error), now, rid))
            return rc == 1

    async def fail(self, row_id: int, error: str, worker_id: str | None = None) -> bool:
        clause = f"status='FAILED', last_error=?, {_CLEAR_LEASE}"
        return await self._finish_sending(clause, (str(error), _sh.now_iso()), row_id, worker_id)

    async def cancel_pending_for_account(
        self, account_id: str, *, reason: str = "account_disconnected"
    ) -> int:
        sql = (
            f"UPDATE notification_outbox SET status='FAILED', last_error=?, {_CLEAR_LEASE}"
            " WHERE account_id=? AND status='PENDING'"
        )
        rc, _ = await self._exec(sql, (str(reason), _sh.now_iso(), str(account_id)))
        return rc

    async def pending(self, limit: int = 100) -> list[Row]:
        sql = (
            "SELECT * FROM notification_outbox WHERE status='PENDING'"
            " ORDER BY available_at, id LIMIT ?"
        )
        return await self._all(sql, (int(limit),))
