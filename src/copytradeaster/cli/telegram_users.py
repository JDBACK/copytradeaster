"""CLI helpers for managing the closed Telegram user allowlist."""

from __future__ import annotations

import sqlite3
import sys
from collections.abc import Callable

from copytradeaster.config import Settings
from copytradeaster.storage.database import Database
from copytradeaster.storage.repositories import TelegramUserRepo


def positive_telegram_id(value: object, field: str) -> int:
    """Normalize a CLI Telegram ID without accepting bools or lossy integers."""
    if isinstance(value, bool):
        raise ValueError(f"{field} must be a positive integer")
    if isinstance(value, int):
        parsed = value
    elif isinstance(value, str):
        text = value.strip()
        if not text or not text.isdecimal():
            raise ValueError(f"{field} must be a positive integer")
        parsed = int(text)
    else:
        raise ValueError(f"{field} must be a positive integer")
    if parsed <= 0:
        raise ValueError(f"{field} must be a positive integer")
    return parsed


def telegram_bool_word(value: object, field: str) -> str:
    return "on" if telegram_bool_value(value, field) else "off"


def telegram_bool_value(value: object, field: str) -> bool:
    if isinstance(value, bool):
        return value
    if isinstance(value, int) and value in {0, 1}:
        return bool(value)
    if isinstance(value, str) and value in {"0", "1"}:
        return value == "1"
    raise ValueError(f"{field} must be stored as 0 or 1")


async def telegram_user_add(
    user_id: object,
    chat_id: object | None = None,
    *,
    load_settings: Callable[[], Settings],
) -> int:
    try:
        telegram_user_id = positive_telegram_id(user_id, "user_id")
        requested_chat_id = None if chat_id is None else positive_telegram_id(chat_id, "chat_id")
    except ValueError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2

    cfg = load_settings()
    async with Database(cfg.db_path) as db:
        await db.migrate()
        try:
            users = TelegramUserRepo(db)
            current = await users.get(telegram_user_id)
            if current is None:
                effective_chat_id = (
                    telegram_user_id if requested_chat_id is None else requested_chat_id
                )
                await users.upsert(telegram_user_id, effective_chat_id, role="USER")
                print(
                    f"added telegram user {telegram_user_id} chat_id={effective_chat_id} role=USER"
                )
                return 0

            effective_chat_id = (
                int(current["chat_id"]) if requested_chat_id is None else requested_chat_id
            )
            notifications_enabled = telegram_bool_value(
                current["notifications_enabled"], "notifications"
            )
            await users.upsert(
                telegram_user_id,
                effective_chat_id,
                role=str(current["role"]),
                account_id=current["account_id"],
                notifications_enabled=notifications_enabled,
                blocked_at=current["blocked_at"],
            )
            print(
                f"already present telegram user {telegram_user_id} "
                f"chat_id={effective_chat_id} role={current['role']} "
                f"account={current['account_id'] or '-'}"
            )
            return 0
        except (ValueError, sqlite3.IntegrityError) as exc:
            print(f"error: cannot add telegram user {telegram_user_id}: {exc}", file=sys.stderr)
            return 2


async def telegram_user_list(*, load_settings: Callable[[], Settings]) -> int:
    cfg = load_settings()
    async with Database(cfg.db_path) as db:
        await db.migrate()
        try:
            rows = await db.fetchall(
                "SELECT telegram_user_id, chat_id, role, account_id, "
                "notifications_enabled, blocked_at, access_enabled FROM telegram_users "
                "ORDER BY telegram_user_id"
            )
            for row in rows:
                notifications = telegram_bool_word(row["notifications_enabled"], "notifications")
                blocked = "yes" if row["blocked_at"] is not None else "no"
                print(
                    f"user_id={row['telegram_user_id']} chat_id={row['chat_id']} "
                    f"role={row['role']} account={row['account_id'] or '-'} "
                    f"access={'on' if row['access_enabled'] else 'off'} "
                    f"notifications={notifications} blocked={blocked}"
                )
            print(f"telegram users: {len(rows)}")
            return 0
        except ValueError as exc:
            print(f"error: {exc}", file=sys.stderr)
            return 1


async def telegram_user_set_blocked(
    user_id: object,
    *,
    blocked: bool,
    load_settings: Callable[[], Settings],
) -> int:
    if not isinstance(blocked, bool):
        print("error: blocked must be a boolean", file=sys.stderr)
        return 2
    try:
        telegram_user_id = positive_telegram_id(user_id, "user_id")
    except ValueError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2

    cfg = load_settings()
    async with Database(cfg.db_path) as db:
        await db.migrate()
        users = TelegramUserRepo(db)
        updated = await users.set_blocked(telegram_user_id, blocked)
        if not updated:
            print(f"error: telegram user {telegram_user_id} not found", file=sys.stderr)
            return 2
        print(f"{'blocked' if blocked else 'unblocked'} telegram user {telegram_user_id}")
        return 0


__all__ = [
    "positive_telegram_id",
    "telegram_bool_value",
    "telegram_bool_word",
    "telegram_user_add",
    "telegram_user_list",
    "telegram_user_set_blocked",
]
