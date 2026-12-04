"""Telegram user ownership and menu-access request repositories."""

from __future__ import annotations

import time
from collections.abc import Iterable
from typing import Any

from aiosqlite import Row

from copytradeaster.storage import sql_helpers as _sh

_UPSERT_USER = _sh.upsert_sql(
    "telegram_users",
    "telegram_user_id chat_id account_id role notifications_enabled blocked_at access_enabled"
    " created_at updated_at",
    "telegram_user_id",
    update="chat_id account_id role notifications_enabled blocked_at access_enabled updated_at",
)
_CUT_DELIVERY_SQL = (
    "INSERT INTO user_event_delivery_state (account_id,environment,scanned_seq,updated_at)"
    " SELECT account_id,environment,MAX(seq),? FROM user_activity_events"
    " WHERE account_id=? AND EXISTS (SELECT 1 FROM app_state"
    " WHERE key='user_event_delivery_rollout_floor') GROUP BY account_id,environment"
    " ON CONFLICT(account_id,environment) DO UPDATE SET"
    " scanned_seq=MAX(user_event_delivery_state.scanned_seq,excluded.scanned_seq),"
    " updated_at=excluded.updated_at"
)
_FAIL_OUTBOX_SQL = (
    "UPDATE notification_outbox SET status='FAILED', last_error=?, updated_at=?"
    " WHERE telegram_user_id=? AND status='PENDING'"
)
_USER_BY_ID = "SELECT * FROM telegram_users WHERE telegram_user_id=?"
_REQ_BY_ID = "SELECT * FROM telegram_access_requests WHERE id=?"
_PENDING_CNT = "SELECT COUNT(*) AS count FROM telegram_access_requests WHERE status='PENDING'"


class AccessRequestQueueFullError(RuntimeError):
    """Raised when the global pending access-request queue reaches its cap."""


async def _validate_account_ownership(
    conn: Any, uid: int, account_id: str | None, current: str | None, *, preserve: bool = False
) -> str | None:
    if preserve and account_id is None and current is not None:
        account_id = str(current)
    if current not in (None, account_id):
        old = await _sh.conn_one(conn, "SELECT enabled FROM accounts WHERE id=?", (current,))
        if old is None or int(old["enabled"]):
            raise _sh.OwnershipConflictError(f"Telegram user {uid} already owns another account")
    if account_id is not None:
        await _sh.require_real_follower(conn, account_id)
        sql = "SELECT telegram_user_id FROM telegram_users WHERE account_id=?"
        owner = await _sh.conn_one(conn, sql, (account_id,))
        if owner is not None and int(owner["telegram_user_id"]) != uid:
            raise _sh.OwnershipConflictError(
                f"account {account_id!r} already has another Telegram owner"
            )
    return account_id


class TelegramUserRepo(_sh.Repo):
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
        uid, cid, now = int(telegram_user_id), int(chat_id), _sh.now_iso()
        async with self.db.transaction() as conn:
            cur = await _sh.conn_one(conn, _USER_BY_ID, (uid,))
            d = dict(cur) if cur is not None else {}
            role = str(d.get("role", "USER")) if role is None else role
            _sh.ensure(role in {"USER", "ADMIN"}, f"unsupported Telegram role: {role!r}")
            acct = await _validate_account_ownership(
                conn, uid, account_id, d.get("account_id"), preserve=True
            )
            dn, da = bool(d.get("notifications_enabled", 1)), bool(d.get("access_enabled", 1))
            notif = int(dn if notifications_enabled is None else notifications_enabled)
            access = int(da if access_enabled is None else access_enabled)
            blk = d.get("blocked_at") if blocked_at is None else blocked_at
            vals = (uid, cid, acct, role, notif, blk, access, now, now)
            await _sh.conn_run(conn, _UPSERT_USER, vals)

    async def get(self, telegram_user_id: int) -> Row | None:
        return await self._one(_USER_BY_ID, (int(telegram_user_id),))

    async def get_all(self, *, limit: int = 11, offset: int = 0) -> list[Row]:
        lim, off = _sh.page_bounds(limit, offset, label="Telegram user")
        sql = (
            "SELECT telegram_user_id, chat_id, account_id, role, notifications_enabled,"
            " blocked_at, access_enabled, created_at, updated_at"
            " FROM telegram_users ORDER BY telegram_user_id LIMIT ? OFFSET ?"
        )
        return await self._all(sql, (lim, off))

    async def by_account(self, account_id: str) -> Row | None:
        return await self._one("SELECT * FROM telegram_users WHERE account_id=?", (account_id,))

    async def set_account(self, telegram_user_id: int, account_id: str | None) -> bool:
        uid, now = int(telegram_user_id), _sh.now_iso()
        async with self.db.transaction() as conn:
            cur = await _sh.conn_one(conn, _USER_BY_ID, (uid,))
            if cur is None:
                raise KeyError(f"unknown Telegram user {telegram_user_id!r}")
            await _validate_account_ownership(conn, uid, account_id, cur["account_id"])
            upd = "UPDATE telegram_users SET account_id=?, updated_at=? WHERE telegram_user_id=?"
            rc, _ = await _sh.conn_run(conn, upd, (account_id, now, uid))
            return rc == 1

    async def clear_account(self, telegram_user_id: int, account_id: str | None = None) -> bool:
        uid, now = int(telegram_user_id), _sh.now_iso()
        extra, tail = (" AND account_id=?", (account_id,)) if account_id is not None else ("", ())
        upd = (
            "UPDATE telegram_users SET account_id=NULL, updated_at=?"
            f" WHERE telegram_user_id=?{extra}"
        )
        async with self.db.transaction() as conn:
            rc, _ = await _sh.conn_run(conn, upd, (now, uid, *tail))
            return rc == 1

    async def _toggle_state(
        self, telegram_user_id: int, enabled: bool, *, include_access: bool
    ) -> bool:
        uid, now, now_ms = int(telegram_user_id), _sh.now_iso(), int(time.time() * 1000)
        async with self.db.transaction() as conn:
            row = await _sh.conn_one(conn, _USER_BY_ID, (uid,))
            if row is None:
                return False
            changed = bool(row["notifications_enabled"]) != enabled
            if changed:
                await _sh.conn_run(conn, _CUT_DELIVERY_SQL, (now_ms, row["account_id"]))
            if not enabled and (changed or include_access):
                await _sh.conn_run(conn, _FAIL_OUTBOX_SQL, ("recipient_disabled", now, uid))
            blk = None if enabled else ((row["blocked_at"] or now) if include_access else now)
            acc, lead = ("access_enabled=?, ", (int(enabled),)) if include_access else ("", ())
            upd = (
                f"UPDATE telegram_users SET {acc}notifications_enabled=?, blocked_at=?,"
                " updated_at=? WHERE telegram_user_id=?"
            )
            rc, _ = await _sh.conn_run(conn, upd, (*lead, int(enabled), blk, now, uid))
            return rc == 1

    async def set_notifications_enabled(self, telegram_user_id: int, enabled: bool) -> bool:
        return await self._toggle_state(telegram_user_id, enabled, include_access=False)

    async def set_blocked(self, telegram_user_id: int, blocked: bool) -> bool:
        return await self._toggle_state(telegram_user_id, not blocked, include_access=True)

    async def set_access_enabled(self, telegram_user_id: int, enabled: bool) -> bool:
        uid, now = int(telegram_user_id), _sh.now_iso()
        upd = "UPDATE telegram_users SET access_enabled=?, updated_at=? WHERE telegram_user_id=?"
        async with self.db.transaction() as conn:
            rc, _ = await _sh.conn_run(conn, upd, (int(enabled), now, uid))
            if rc == 1 and not enabled:
                await _sh.conn_run(conn, _FAIL_OUTBOX_SQL, ("recipient_revoked", now, uid))
            return rc == 1

    async def disable_notifications(self, telegram_user_id: int) -> bool:
        now = _sh.now_iso()
        sql = (
            "UPDATE telegram_users SET notifications_enabled=0, blocked_at=COALESCE(blocked_at, ?),"
            " updated_at=? WHERE telegram_user_id=?"
        )
        rc, _ = await self._exec(sql, (now, now, int(telegram_user_id)))
        return rc == 1

    async def notification_recipients(
        self, *, telegram_user_ids: Iterable[int] | None = None, role: str | None = None
    ) -> list[Row]:
        clauses, params = ["access_enabled=1", "notifications_enabled=1", "blocked_at IS NULL"], []
        if role is not None:
            clauses.append("role=?")
            params.append(role)
        if telegram_user_ids is not None:
            ids = [int(v) for v in telegram_user_ids]
            if not ids:
                return []
            clauses.append(f"telegram_user_id IN ({_sh.marks(len(ids))})")
            params.extend(ids)
        sql = (
            f"SELECT * FROM telegram_users WHERE {' AND '.join(clauses)} ORDER BY telegram_user_id"
        )
        return await self._all(sql, tuple(params))


class TelegramAccessRequestRepo(_sh.Repo):
    @staticmethod
    async def _req_or_raise(conn: Any, rid: int, msg: str) -> Row:
        row = await _sh.conn_one(conn, _REQ_BY_ID, (rid,))
        if row is None:
            raise RuntimeError(msg)
        return row

    async def get(self, request_id: int) -> Row | None:
        return await self._one(_REQ_BY_ID, (int(request_id),))

    async def latest_for_user(self, telegram_user_id: int) -> Row | None:
        sql = (
            "SELECT * FROM telegram_access_requests WHERE telegram_user_id=?"
            " ORDER BY id DESC LIMIT 1"
        )
        return await self._one(sql, (int(telegram_user_id),))

    async def create_pending(
        self,
        telegram_user_id: int,
        chat_id: int,
        *,
        username: str | None,
        display_name: str | None,
        max_pending: int | None = None,
    ) -> Row:
        kw = {"username": username, "display_name": display_name, "max_pending": max_pending}
        return (await self.create_pending_result(telegram_user_id, chat_id, **kw))[0]

    async def create_pending_result(
        self,
        telegram_user_id: int,
        chat_id: int,
        *,
        username: str | None,
        display_name: str | None,
        max_pending: int | None = None,
    ) -> tuple[Row, bool]:
        uid, cid, now = int(telegram_user_id), int(chat_id), _sh.now_iso()
        sel = (
            "SELECT * FROM telegram_access_requests"
            " WHERE telegram_user_id=? AND status='PENDING' ORDER BY id DESC LIMIT 1"
        )
        ins = (
            "INSERT INTO telegram_access_requests(telegram_user_id, chat_id, username,"
            " display_name, status, requested_at) VALUES (?,?,?,?,'PENDING',?)"
        )
        async with self.db.transaction() as conn:
            if (cur := await _sh.conn_one(conn, sel, (uid,))) is not None:
                return cur, False
            if max_pending is not None:
                cnt = await _sh.conn_one(conn, _PENDING_CNT)
                if (0 if cnt is None else int(cnt["count"])) >= int(max_pending):
                    raise AccessRequestQueueFullError("pending access request queue is full")
            _, req_id = await _sh.conn_run(conn, ins, (uid, cid, username, display_name, now))
            if req_id is None:
                raise RuntimeError("access request insert did not return an ID")
            msg = "access request disappeared after insert"
            return await self._req_or_raise(conn, int(req_id), msg), True

    async def pending(self, *, limit: int = 11, offset: int = 0) -> list[Row]:
        lim, off = _sh.page_bounds(limit, offset, label="access request")
        sql = (
            "SELECT * FROM telegram_access_requests WHERE status='PENDING'"
            " ORDER BY id LIMIT ? OFFSET ?"
        )
        return await self._all(sql, (lim, off))

    async def pending_count(self) -> int:
        row = await self._one(_PENDING_CNT)
        return 0 if row is None else int(row["count"])

    async def decide(
        self, request_id: int, admin_user_id: int, *, approve: bool
    ) -> tuple[Row, bool]:
        rid, now = int(request_id), _sh.now_iso()
        dec_sql = (
            "UPDATE telegram_access_requests SET status=?, decided_at=?, decided_by=?"
            " WHERE id=? AND status='PENDING'"
        )
        async with self.db.transaction() as conn:
            req = await _sh.conn_one(conn, _REQ_BY_ID, (rid,))
            if req is None:
                raise KeyError(f"unknown Telegram access request {request_id!r}")
            if str(req["status"]) != "PENDING":
                return req, False
            if approve:
                target, cid = int(req["telegram_user_id"]), int(req["chat_id"])
                user = await _sh.conn_one(conn, _USER_BY_ID, (target,))
                c_sql = "SELECT telegram_user_id FROM telegram_users WHERE chat_id=?"
                owner = await _sh.conn_one(conn, c_sql, (cid,))
                if owner is not None and int(owner["telegram_user_id"]) != target:
                    msg = "private Telegram chat already has another owner"
                    raise _sh.OwnershipConflictError(msg)
                if user is None:
                    vals = (target, cid, None, "USER", 1, None, 1, now, now)
                    await _sh.conn_run(conn, _UPSERT_USER, vals)
                elif int(user["chat_id"]) != cid:
                    msg = "Telegram access request does not match the stored private chat"
                    raise _sh.OwnershipConflictError(msg)
                else:
                    upd = (
                        "UPDATE telegram_users SET access_enabled=1, updated_at=?"
                        " WHERE telegram_user_id=?"
                    )
                    await _sh.conn_run(conn, upd, (now, target))
            status = "APPROVED" if approve else "REJECTED"
            await _sh.conn_run(conn, dec_sql, (status, now, int(admin_user_id), rid))
            msg = "access request disappeared after decision"
            return await self._req_or_raise(conn, rid, msg), True
