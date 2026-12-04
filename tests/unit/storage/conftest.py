"""Shared SQLite migration and schema helpers for storage unit tests."""

from __future__ import annotations

from copytradeaster.storage.database import MIGRATIONS, Database


async def apply_through(database: Database, last_version: int) -> None:
    assert database.conn is not None
    for version, entry in enumerate(MIGRATIONS[: last_version + 1]):
        await database.conn.execute("BEGIN")
        for step in entry if isinstance(entry, tuple) else (entry,):
            await database.conn.execute(step)
        await database.conn.execute("INSERT INTO schema_migrations(version) VALUES (?)", (version,))
        await database.conn.commit()


async def schema_names(database: Database) -> tuple[set[str], set[str]]:
    tables = await database.fetchall(
        "SELECT name FROM sqlite_master WHERE type='table' ORDER BY name"
    )
    indexes = await database.fetchall(
        "SELECT name FROM sqlite_master WHERE type='index' ORDER BY name"
    )
    return ({r["name"] for r in tables}, {r["name"] for r in indexes})
