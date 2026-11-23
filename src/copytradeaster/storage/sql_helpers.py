"""Shared transaction/cursor helpers and ownership guards for SQLite repositories."""

from __future__ import annotations

import sqlite3
from datetime import UTC, datetime
from typing import Any


def _now_iso() -> str:
    return datetime.now(UTC).isoformat()


def _as_iso(value: datetime | str | None) -> str:
    if value is None:
        return _now_iso()
    if isinstance(value, datetime):
        if value.tzinfo is None:
            value = value.replace(tzinfo=UTC)
        return value.astimezone(UTC).isoformat()
    text = str(value)
    try:
        parsed = datetime.fromisoformat(text.replace("Z", "+00:00"))
    except ValueError:
        return text
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=UTC)
    return parsed.astimezone(UTC).isoformat()


async def _conn_fetchone(conn: Any, sql: str, params: tuple = ()) -> Any | None:
    """Fetch one row and always close the transaction-local cursor."""
    cur = await conn.execute(sql, params)
    try:
        return await cur.fetchone()
    finally:
        await cur.close()


async def _conn_fetchall(conn: Any, sql: str, params: tuple = ()) -> list[Any]:
    """Fetch all rows and always close the transaction-local cursor."""
    cur = await conn.execute(sql, params)
    try:
        return list(await cur.fetchall())
    finally:
        await cur.close()


async def _conn_execute(conn: Any, sql: str, params: tuple = ()) -> tuple[int, int | None]:
    """Execute one statement and finalize its cursor before returning."""
    cur = await conn.execute(sql, params)
    try:
        return cur.rowcount, cur.lastrowid
    finally:
        await cur.close()


class OwnershipConflictError(sqlite3.IntegrityError):
    """Raised when a Telegram owner/account relation would be stolen."""


async def _require_real_follower(conn: Any, account_id: str) -> None:
    row = await _conn_fetchone(
        conn,
        "SELECT role, execution_mode FROM accounts WHERE id=?",
        (account_id,),
    )
    if (
        row is None
        or str(row["role"]) != "follower"
        or str(row["execution_mode"] or "REAL") != "REAL"
    ):
        raise OwnershipConflictError(f"account {account_id!r} must be an existing REAL follower")


__all__ = [
    "OwnershipConflictError",
    "_as_iso",
    "_conn_execute",
    "_conn_fetchall",
    "_conn_fetchone",
    "_now_iso",
    "_require_real_follower",
]
