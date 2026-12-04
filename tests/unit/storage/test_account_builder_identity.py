"""P2.6 storage regression tests: durable Builder identity lifecycle."""

from __future__ import annotations

from pathlib import Path

from copytradeaster.storage.database import MIGRATIONS, Database
from copytradeaster.storage.repositories import AccountRepo
from tests.unit.storage.conftest import apply_through

USER = "0x1111111111111111111111111111111111111111"
BUILDER = "0x2576e9E40A9280721CC15c57BA2F2E1C1c536EF8"
_NULL_PROOF = {
    "builder_address": None,
    "builder_name": None,
    "builder_max_fee_rate": None,
    "builder_agent_expires_at_ms": None,
    "builder_verified_at": None,
}
_PROOF = {
    "builder_address": BUILDER,
    "builder_name": "copytradeaster",
    "builder_max_fee_rate": "0.0001",
    "builder_agent_expires_at_ms": 2_000_000_000_000,
    "builder_verified_at": "2026-09-03T12:00:00+00:00",
}


async def _seed_builder(db: Database, account_id: str = "tg-7") -> AccountRepo:
    repo = AccountRepo(db)
    await repo.upsert(account_id, "follower", account_id, USER)
    await repo.set_builder_snapshot(account_id, **_PROOF)
    return repo


async def test_fresh_account_is_direct_without_builder_proof(db: Database):
    await AccountRepo(db).upsert("tg-7", "follower", "tg-7", USER)
    snap = await AccountRepo(db).get_builder_snapshot("tg-7")
    assert snap is not None and snap["identity_source"] == "direct"
    assert all(snap[k] is None for k in _NULL_PROOF)


async def test_migration_backfills_existing_rows_as_direct(tmp_path: Path):
    p26_start = next(i for i, s in enumerate(MIGRATIONS) if "identity_source" in s)
    async with Database(tmp_path / "legacy.sqlite3") as database:
        await apply_through(database, p26_start - 1)
        await AccountRepo(database).upsert("tg-legacy", "follower", "tg-legacy", USER)
        assert await database.migrate() == len(MIGRATIONS) - p26_start
        snap = await AccountRepo(database).get_builder_snapshot("tg-legacy")
    assert snap is not None and snap["identity_source"] == "direct"
    assert all(snap[k] is None for k in _NULL_PROOF)


async def test_set_builder_snapshot_marks_builder_with_complete_proof(db: Database):
    repo = await _seed_builder(db)
    snap = await repo.get_builder_snapshot("tg-7")
    assert snap is not None and snap["identity_source"] == "builder"
    assert all(snap[k] == v for k, v in _PROOF.items())


async def test_set_identity_direct_clears_old_builder_proof(db: Database):
    repo = await _seed_builder(db)
    await repo.set_identity_direct("tg-7")
    snap = await repo.get_builder_snapshot("tg-7")
    assert snap is not None and snap["identity_source"] == "direct"
    assert all(snap[k] is None for k in _NULL_PROOF)


async def test_clear_builder_snapshot_invalidates_proof_without_source_flip(db: Database):
    repo = await _seed_builder(db)
    await repo.clear_builder_snapshot("tg-7")
    snap = await repo.get_builder_snapshot("tg-7")
    assert (
        snap is not None and snap["builder_address"] is None and snap["builder_verified_at"] is None
    )


async def test_reconnect_after_clear_gets_no_old_proof(db: Database):
    repo = await _seed_builder(db)
    await repo.clear_builder_snapshot("tg-7")
    snap = await repo.get_builder_snapshot("tg-7")
    assert snap is not None
    assert (snap["builder_address"], snap["builder_max_fee_rate"], snap["builder_verified_at"]) == (
        None,
        None,
        None,
    )
