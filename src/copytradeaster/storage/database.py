"""SQLite (aiosqlite, WAL) connection, migration runner, and process-local read caches."""

from __future__ import annotations

import asyncio
import os
from collections.abc import AsyncIterator, Callable
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any

import aiosqlite

from copytradeaster.storage import migrations as _m
from copytradeaster.storage import sql_helpers as _sh

MIGRATIONS, _ALLOWED_PRAGMA_TABLES = _m.MIGRATIONS, _m.ALLOWED_PRAGMA_TABLES
CASEFOLD_ADDRESS_INDEX_VERSION = _m.CASEFOLD_ADDRESS_INDEX_VERSION
RECOVERY_CONTEXT_INDEX_VERSION = _m.RECOVERY_CONTEXT_INDEX_VERSION
EXTERNAL_CLOSE_INDEX_VERSION = _m.EXTERNAL_CLOSE_INDEX_VERSION
SQLITE_BUSY_TIMEOUT_MS = 30_000
_SHARED_DIRS: frozenset[Path] = frozenset({Path("/"), Path("/tmp"), Path("/var/tmp")})
_PRAGMAS = (
    "journal_mode=WAL",
    "temp_store=MEMORY",
    "foreign_keys=ON",
    f"busy_timeout={SQLITE_BUSY_TIMEOUT_MS}",
)


def _enforce_modes(db_path: Path, *, dir_only: bool = False) -> None:
    targets = (
        (db_path.parent,) if dir_only else (db_path, Path(f"{db_path}-wal"), Path(f"{db_path}-shm"))
    )
    for p in targets:
        try:
            if dir_only:
                owned = not hasattr(os, "getuid") or p.stat().st_uid == os.getuid()
                if p.resolve() not in _SHARED_DIRS and owned:
                    os.chmod(p, 0o700)
            elif p.exists():
                os.chmod(p, 0o600)
        except OSError:
            pass


class MigrationConflictError(RuntimeError):
    """Fail closed with an actionable diagnostic for unsafe legacy data."""


def _read_data_version(raw_conn: Any) -> int | None:
    cur = raw_conn.execute("PRAGMA data_version")
    try:
        row = cur.fetchone()
    finally:
        cur.close()
    return None if row is None else int(row[0])


def _fetch_mode(cur: Any, mode: str) -> Any:
    if mode == "write":
        return (cur.rowcount, cur.lastrowid)
    return list(cur.fetchall()) if mode == "all" else cur.fetchone()


def _run_raw_sql(
    raw_conn: Any, sql: str, params: tuple, mode: str, is_mem: bool
) -> tuple[Any, int | None]:
    is_write = mode in ("write", "write_returning")
    try:
        cur = raw_conn.execute(sql, params)
        try:
            res = _fetch_mode(cur, mode)
        finally:
            cur.close()
        if is_write and raw_conn.in_transaction:
            raw_conn.commit()
        return res, (None if is_mem else _read_data_version(raw_conn))
    except BaseException:
        if is_write and raw_conn.in_transaction:
            raw_conn.rollback()
        raise


class Database:
    """Async SQLite connection manager with WAL, migrations, and coherent read caches."""

    _CMD_META_MAX = 4096

    def __init__(self, path: Path) -> None:
        raw = str(path)
        self.path, self._is_memory = path, raw == ":memory:" or raw.startswith("file::memory:")
        self.conn: aiosqlite.Connection | None = None
        self.write_lock, self._data_version = asyncio.Lock(), None
        sb, ca, cl, ol = (_sh.KeyedTableCache() for _ in range(4))
        leg = _sh.KeyedTableCache(group_fn=lambda k: k[0])
        self._sync_basis_cache, self._copy_trade_active_cache = sb, ca
        self._copy_trade_latest_cache, self._close_leg_cache = cl, leg
        self._order_links_trade_cache, self._cmd_meta = ol, {}
        self._all_caches = (sb, ca, cl, leg, ol)
        self._sql_caches = (
            ("sync_basis", (sb,)),
            ("copy_trades", (ca, cl)),
            ("execution_commands", (leg,)),
            ("order_links", (ol,)),
        )

    def _require_conn(self, msg: str = "Database.connect() must be called first") -> Any:
        if self.conn is None:
            raise RuntimeError(msg)
        return self.conn

    def _clear_all_caches(self) -> None:
        for c in self._all_caches:
            c.invalidate_all()
        self._cmd_meta.clear()

    def _observe_data_version(self, version: int | None) -> bool:
        if version is None:
            return False
        prev, self._data_version = self._data_version, version
        if prev is not None and version != prev:
            self._clear_all_caches()
            return True
        return False

    async def sync_external_writes(self) -> bool:
        if self._is_memory or self.conn is None:
            return False
        raw, fn = getattr(self.conn, "_conn", None), getattr(self.conn, "_execute", None)
        if raw is not None and callable(fn):
            return self._observe_data_version(await fn(_read_data_version, raw))
        row = await _sh.conn_one(self.conn, "PRAGMA data_version")
        return self._observe_data_version(None if row is None else int(row[0]))

    def _invalidate_for_sql(self, sql: str) -> None:
        low = sql.lower()
        for table, caches in self._sql_caches:
            if table in low:
                for c in caches:
                    c.invalidate_all()

    def _record_cmd_meta(self, command_key: str, account_id: str, kind: str) -> None:
        if len(self._cmd_meta) >= self._CMD_META_MAX:
            self._cmd_meta.clear()
        self._cmd_meta[command_key] = (account_id, kind)

    async def __aenter__(self) -> Database:
        if self.conn is None:
            await self.connect()
        return self

    async def __aexit__(self, exc_type: object, exc: object, tb: object) -> None:
        await self.close()

    async def connect(self) -> None:
        if not self._is_memory:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            _enforce_modes(self.path, dir_only=True)
        # Autocommit avoids implicit open transactions across awaited fan-outs.
        self.conn = conn = await aiosqlite.connect(self.path, isolation_level=None)
        try:
            conn.row_factory = aiosqlite.Row
            for pragma in _PRAGMAS:
                await _sh.conn_run(conn, f"PRAGMA {pragma}")
            self._data_version = None
            self._clear_all_caches()
            await self.sync_external_writes()
        except BaseException:
            await self.close()
            raise
        if not self._is_memory:
            _enforce_modes(self.path)

    async def migrate(self) -> int:
        conn = self._require_conn("Database.connect() must be called before migrate()")
        await _sh.conn_run(conn, MIGRATIONS[0])
        await conn.commit()
        row = await _sh.conn_one(conn, "SELECT COALESCE(MAX(version), -1) FROM schema_migrations")
        last_ver, applied = (-1 if row is None else int(row[0])), 0
        ins_v = "INSERT INTO schema_migrations(version) VALUES (?)"
        for ver in range(last_ver + 1, len(MIGRATIONS)):
            await _sh.conn_run(conn, "BEGIN")
            try:
                if ver == CASEFOLD_ADDRESS_INDEX_VERSION:
                    await self._assert_casefold_addresses_unique()
                entry = MIGRATIONS[ver]
                skip_col = ver == RECOVERY_CONTEXT_INDEX_VERSION and await self._column_exists(
                    "execution_commands", "recovery_context"
                )
                steps = () if skip_col else (entry if isinstance(entry, tuple) else (entry,))
                for step in steps:
                    await _sh.conn_run(conn, step)
                await _sh.conn_run(conn, ins_v, (ver,))
                await conn.commit()
                applied += 1
            except Exception:
                await conn.rollback()
                raise
        if not self._is_memory:
            _enforce_modes(self.path)
        return applied

    async def _column_exists(self, table: str, column: str) -> bool:
        conn = self._require_conn()
        _sh.ensure(
            table in _ALLOWED_PRAGMA_TABLES, f"unsupported table for schema check: {table!r}"
        )
        rows = await _sh.conn_all(conn, f"PRAGMA table_info({table})")
        return any(str(r["name"]) == column for r in rows)

    async def _assert_casefold_addresses_unique(self) -> None:
        sql = (
            "SELECT group_concat(id, ',') AS account_ids FROM accounts"
            " GROUP BY lower(user_address) HAVING COUNT(*) > 1"
            " ORDER BY lower(user_address) LIMIT 10"
        )
        if rows := await _sh.conn_all(self._require_conn(), sql):
            conflicts = "; ".join(str(r["account_ids"]) for r in rows)
            raise MigrationConflictError(
                f"case-insensitive duplicate Aster user addresses in accounts: {conflicts}."
                " Disable and resolve the duplicate account rows before restart"
            )

    async def close(self) -> None:
        self._data_version = None
        self._clear_all_caches()
        if self.conn is not None:
            await self.conn.close()
            self.conn = None

    async def execute(self, sql: str, params: tuple = ()) -> aiosqlite.Cursor:
        conn = self._require_conn()
        is_read = sql.lstrip()[:7].upper().startswith(("SELECT", "PRAGMA", "EXPLAIN"))
        if not is_read:
            self._clear_all_caches()
        try:
            return await conn.execute(sql, params)
        finally:
            if not is_read:
                self._clear_all_caches()

    async def _run_sql(
        self,
        sql: str,
        params: tuple,
        mode: str,
        skip_inv: bool = False,
        on_commit: Callable[..., None] | None = None,
    ) -> Any:
        conn, is_write = self._require_conn(), mode in ("write", "write_returning")
        raw, fn = getattr(conn, "_conn", None), getattr(conn, "_execute", None)
        if raw is not None and callable(fn):
            result, dv = await fn(_run_raw_sql, raw, sql, params, mode, self._is_memory)
            self._observe_data_version(dv)
        else:
            cur = await self.execute(sql, params)
            try:
                if mode == "write":
                    result = (cur.rowcount, cur.lastrowid)
                else:
                    result = list(await cur.fetchall()) if mode == "all" else await cur.fetchone()
            finally:
                await cur.close()
            if is_write:
                try:
                    await conn.commit()
                except BaseException:
                    await conn.rollback()
                    self._clear_all_caches()
                    raise
        if is_write:
            if on_commit is not None:
                on_commit(result) if mode == "write_returning" else on_commit()
            elif not skip_inv:
                self._invalidate_for_sql(sql)
        return result

    async def execute_write(
        self,
        sql: str,
        params: tuple = (),
        *,
        _skip_cache_invalidation: bool = False,
        _on_commit: Callable[[], None] | None = None,
    ) -> tuple[int, int | None]:
        async with self.write_lock:
            return await self._run_sql(sql, params, "write", _skip_cache_invalidation, _on_commit)

    async def execute_write_returning(
        self,
        sql: str,
        params: tuple = (),
        *,
        _skip_cache_invalidation: bool = False,
        _on_commit: Callable[[Any], None] | None = None,
    ) -> Any:
        skip, cb = _skip_cache_invalidation, _on_commit
        async with self.write_lock:
            return await self._run_sql(sql, params, "write_returning", skip, cb)

    @asynccontextmanager
    async def transaction(self, *, immediate: bool = True) -> AsyncIterator[aiosqlite.Connection]:
        self._require_conn()
        async with self.write_lock:
            conn = self._require_conn()
            await _sh.conn_run(conn, "BEGIN IMMEDIATE" if immediate else "BEGIN")
            try:
                yield conn
                await conn.commit()
            except BaseException:
                await conn.rollback()
                raise
            finally:
                self._clear_all_caches()

    async def fetchone(self, sql: str, params: tuple = ()) -> Any | None:
        return await self._run_sql(sql, params, "one")

    async def fetchall(self, sql: str, params: tuple = ()) -> list[Any]:
        return await self._run_sql(sql, params, "all")
