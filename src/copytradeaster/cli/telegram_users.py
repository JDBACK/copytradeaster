"""CLI helpers for managing the closed Telegram user allowlist."""

from __future__ import annotations

import sqlite3
import sys
from collections.abc import AsyncIterator, Callable
from contextlib import asynccontextmanager

from copytradeaster.config import Settings
from copytradeaster.storage.database import Database
from copytradeaster.storage.repositories import TelegramUserRepo


def _err(msg: str, rc: int = 2) -> int:
    print(f"error: {msg}", file=sys.stderr)
    return rc


def positive_telegram_id(value: object, field: str) -> int:
    """Normalize a CLI Telegram ID without accepting bools or lossy integers."""
    if not isinstance(value, bool):
        if isinstance(value, int) and value > 0:
            return value
        if isinstance(value, str) and (t := value.strip()).isdecimal() and (p := int(t)) > 0:
            return p
    raise ValueError(f"{field} must be a positive integer")


def telegram_bool_value(value: object, field: str) -> bool:
    if isinstance(value, bool) or (isinstance(value, int) and value in {0, 1}):
        return bool(value)
    if isinstance(value, str) and value in {"0", "1"}:
        return value == "1"
    raise ValueError(f"{field} must be stored as 0 or 1")


@asynccontextmanager
async def _open_db(load_settings: Callable[[], Settings]) -> AsyncIterator[Database]:
    async with Database(load_settings().db_path) as db:
        await db.migrate()
        yield db


async def telegram_user_add(
    user_id: object, chat_id: object | None = None, *, load_settings: Callable[[], Settings]
) -> int:
    try:
        uid = positive_telegram_id(user_id, "user_id")
        req_chat = None if chat_id is None else positive_telegram_id(chat_id, "chat_id")
    except ValueError as exc:
        return _err(str(exc))
    async with _open_db(load_settings) as db:
        try:
            users = TelegramUserRepo(db)
            cur = await users.get(uid)
            eff = (uid if cur is None else int(cur["chat_id"])) if req_chat is None else req_chat
            role = "USER" if cur is None else str(cur["role"])
            notif = (
                True
                if cur is None
                else telegram_bool_value(cur["notifications_enabled"], "notifications")
            )
            aid = None if cur is None else cur["account_id"]
            blk = None if cur is None else cur["blocked_at"]
            await users.upsert(
                uid, eff, role=role, account_id=aid, notifications_enabled=notif, blocked_at=blk
            )
            if cur is None:
                print(f"added telegram user {uid} chat_id={eff} role=USER")
            else:
                acc = aid or "-"
                print(
                    f"already present telegram user {uid} chat_id={eff} role={role} account={acc}"
                )
            return 0
        except (ValueError, sqlite3.IntegrityError) as exc:
            return _err(f"cannot add telegram user {uid}: {exc}")


async def telegram_user_list(*, load_settings: Callable[[], Settings]) -> int:
    q = (
        "SELECT telegram_user_id, chat_id, role, account_id, notifications_enabled, "
        "blocked_at, access_enabled FROM telegram_users ORDER BY telegram_user_id"
    )
    async with _open_db(load_settings) as db:
        try:
            rows = await db.fetchall(q)
            for r in rows:
                n = (
                    "on"
                    if telegram_bool_value(r["notifications_enabled"], "notifications")
                    else "off"
                )
                blk, acc = "yes" if r["blocked_at"] is not None else "no", r["account_id"] or "-"
                access = "on" if r["access_enabled"] else "off"
                print(
                    f"user_id={r['telegram_user_id']} chat_id={r['chat_id']} role={r['role']} "
                    f"account={acc} access={access} notifications={n} blocked={blk}"
                )
            print(f"telegram users: {len(rows)}")
            return 0
        except ValueError as exc:
            return _err(str(exc), 1)


async def telegram_user_set_blocked(
    user_id: object, *, blocked: bool, load_settings: Callable[[], Settings]
) -> int:
    if not isinstance(blocked, bool):
        return _err("blocked must be a boolean")
    try:
        uid = positive_telegram_id(user_id, "user_id")
    except ValueError as exc:
        return _err(str(exc))
    async with _open_db(load_settings) as db:
        if not await TelegramUserRepo(db).set_blocked(uid, blocked):
            return _err(f"telegram user {uid} not found")
        print(f"{'blocked' if blocked else 'unblocked'} telegram user {uid}")
        return 0
