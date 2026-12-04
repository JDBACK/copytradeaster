"""Shared cursor helpers, upsert builder, table cache, and ownership guards for SQLite repos."""

from __future__ import annotations

import sqlite3
from collections.abc import Awaitable, Callable, Sequence
from functools import partial
from typing import Any

from copytradeaster.domain.coercion import as_utc_iso, now_utc_iso
from copytradeaster.storage.migrations import ALLOWED_PRAGMA_TABLES

as_iso, now_iso = as_utc_iso, now_utc_iso


class Repo:
    def __init__(self, db: Any) -> None:
        self.db = db

    async def _one(self, sql: str, params: tuple = ()) -> Any | None:
        return await self.db.fetchone(sql, params)

    async def _all(self, sql: str, params: tuple = ()) -> list[Any]:
        return await self.db.fetchall(sql, params)

    async def _exec(self, sql: str, params: tuple = (), **kw: Any) -> tuple[int, int | None]:
        return await self.db.execute_write(sql, params, **kw)


class HistoryRepo(Repo):
    def __init__(self, db: Any) -> None:
        super().__init__(db)
        self._db = db


class KeyedTableCache:
    __slots__ = ("_bulk_ver", "_group_fn", "_group_ver", "_key_ver", "_max_entries", "_values")

    def __init__(self, max_entries: int = 4096, *, group_fn: Callable[[Any], Any] | None = None):
        self._max_entries, self._group_fn, self._bulk_ver = max_entries, group_fn, 0
        self._group_ver: dict[Any, int] = {}
        self._key_ver: dict[Any, int] = {}
        self._values: dict[Any, Any] = {}

    def _bump(self, d: dict[Any, int], key: Any) -> bool:
        if len(d) >= self._max_entries:
            self.invalidate_all()
            return False
        d[key] = d.get(key, 0) + 1
        return True

    def token(self, key: Any) -> tuple[int, int, int]:
        gv = 0 if self._group_fn is None else self._group_ver.get(self._group_fn(key), 0)
        return (self._bulk_ver, gv, self._key_ver.get(key, 0))

    def get(self, key: Any) -> tuple[bool, Any]:
        return (True, self._values[key]) if key in self._values else (False, None)

    def put_if_fresh(self, key: Any, value: Any, token: tuple[int, int, int]) -> None:
        if self.token(key) == token:
            if len(self._values) >= self._max_entries:
                self.invalidate_all()
            else:
                self._values[key] = value

    def invalidate_key(self, key: Any) -> None:
        if self._bump(self._key_ver, key):
            self._values.pop(key, None)

    def invalidate_group(self, group: Any) -> None:
        if self._group_fn is None:
            self.invalidate_all()
        elif self._bump(self._group_ver, group):
            for k in [k for k in self._values if self._group_fn(k) == group]:
                self._values.pop(k, None)

    def set_after_commit(self, key: Any, value: Any) -> None:
        if len(self._values) >= self._max_entries:
            self.invalidate_all()
        self._key_ver[key] = self._key_ver.get(key, 0) + 1
        self._values[key] = value

    def invalidate_all(self) -> None:
        self._bulk_ver += 1
        for d in (self._group_ver, self._key_ver, self._values):
            d.clear()


def marks(n: int) -> str:
    return ",".join("?" * n)


def ensure(cond: object, msg: str) -> None:
    if not cond:
        raise ValueError(msg)


def check_int(value: int, msg: str, lo: int = 0, hi: int | None = None) -> None:
    if type(value) is not int or value < lo or (hi is not None and value > hi):
        raise ValueError(msg)


def check_range(start_ms: int, end_ms: int, msg: str) -> None:
    if type(start_ms) is not int or type(end_ms) is not int or start_ms < 0 or end_ms < start_ms:
        raise ValueError(msg)


def upsert_sql(
    table: str, cols: str, conflict: str, update: str | None = None, *, where: str = ""
) -> str:
    ensure(table in ALLOWED_PRAGMA_TABLES, f"unsupported table: {table!r}")
    col_list = cols.split()
    cset = {c.strip() for c in conflict.split(",")}
    upd = [c for c in col_list if c not in cset] if update is None else update.split()
    sets = ",".join(f"{c}=excluded.{c}" for c in upd)
    tail = f" WHERE {where}" if where else ""
    return (
        f"INSERT INTO {table}({','.join(col_list)}) VALUES ({marks(len(col_list))})"
        f" ON CONFLICT({conflict}) DO UPDATE SET {sets}{tail}"
    )


async def conn_run(conn: Any, sql: str, params: tuple[Any, ...] = (), *, mode: str = "exec") -> Any:
    cur = await conn.execute(sql, params)
    try:
        if mode == "exec":
            return cur.rowcount, cur.lastrowid
        return list(await cur.fetchall()) if mode == "all" else await cur.fetchone()
    finally:
        await cur.close()


conn_one = partial(conn_run, mode="one")
conn_all = partial(conn_run, mode="all")
_conn_execute, _conn_fetchone, _conn_fetchall = conn_run, conn_one, conn_all


async def conn_many(conn: Any, sql: str, params_seq: Sequence[tuple[Any, ...]]) -> None:
    cur = await conn.executemany(sql, params_seq)
    await cur.close()


async def cached_read(
    cache: Any, key: Any, loader: Callable[[], Awaitable[Any]], *, copy_list: bool = False
) -> Any:
    if cache is None:
        return await loader()
    hit, value = cache.get(key)
    if hit:
        return list(value) if copy_list else value
    token, value = cache.token(key), await loader()
    cache.put_if_fresh(key, list(value) if copy_list else value, token)
    return value


def page_bounds(limit: int, offset: int, *, label: str, max_limit: int = 101) -> tuple[int, int]:
    ok_lim = not isinstance(limit, bool) and 1 <= int(limit) <= max_limit
    ensure(ok_lim, f"{label} page limit must be between 1 and {max_limit}")
    ok_off = not isinstance(offset, bool) and int(offset) >= 0
    ensure(ok_off, f"{label} page offset must be non-negative")
    return int(limit), int(offset)


class OwnershipConflictError(sqlite3.IntegrityError):
    """Raised when a Telegram owner/account relation would be stolen."""


async def require_real_follower(conn: Any, account_id: str) -> None:
    r = await conn_one(conn, "SELECT role, execution_mode FROM accounts WHERE id=?", (account_id,))
    if r is None or str(r["role"]) != "follower" or str(r["execution_mode"] or "REAL") != "REAL":
        raise OwnershipConflictError(f"account {account_id!r} must be an existing REAL follower")
