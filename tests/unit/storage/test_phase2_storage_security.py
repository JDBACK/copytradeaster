"""Phase 2 Track 2 regression tests for storage security, lifecycle, and coverage."""

from __future__ import annotations

import json
import os
import stat
from pathlib import Path
from unittest.mock import AsyncMock

import aiosqlite
import pytest
from cryptography.exceptions import InvalidTag

from copytradeaster.credentials import crypto as crypto_mod
from copytradeaster.history.reader import Span, Window, WindowRead
from copytradeaster.storage.database import Database
from copytradeaster.storage.events import EventRepository
from copytradeaster.storage.history import (
    HistoryRepository,
    HistoryScope,
    _bound_span,
    _insert_facts,
)
from copytradeaster.storage.onboarding_repos import BuilderOnboardingAttemptsRepo
from copytradeaster.storage.repositories import (
    AccessRequestQueueFullError,
    AccountRepo,
    BuilderOnboardingAttempt,
    NotificationOutboxRepo,
    TelegramAccessRequestRepo,
    TelegramUserRepo,
)
from tests.support.factories import make_fill


async def test_database_async_context_manager_and_sec10_file_modes(tmp_path: Path) -> None:
    nested, db_path = tmp_path / "secure_data", tmp_path / "secure_data" / "copytrade.sqlite3"
    async with Database(db_path) as db:
        await db.migrate()
        assert db.conn is not None
        assert stat.S_IMODE(os.stat(nested).st_mode) == 0o700
        assert stat.S_IMODE(os.stat(db_path).st_mode) == 0o600
        for sfx in ("-wal", "-shm"):
            if (sc := Path(f"{db_path}{sfx}")).exists():
                assert stat.S_IMODE(os.stat(sc).st_mode) == 0o600
    assert db.conn is None
    with pytest.raises(RuntimeError, match="boom"):
        async with Database(db_path) as db_err:
            raise RuntimeError("boom")
    assert db_err.conn is None


async def test_database_connect_memory_skips_chmod_and_closes_on_pragma_failure(
    tmp_path: Path, monkeypatch
) -> None:
    async with Database(":memory:") as mem:
        await mem.migrate()
        assert mem.conn is not None
    assert mem.conn is None
    closed = False

    class _Fail:
        row_factory = None

        async def execute(self, sql: str, *_a, **_kw):
            if "journal_mode" in sql:
                raise aiosqlite.OperationalError("database is locked")
            return AsyncMock(close=AsyncMock())

        async def close(self) -> None:
            nonlocal closed
            closed = True

    async def fake_connect(_p, **_kw):
        return _Fail()

    monkeypatch.setattr(aiosqlite, "connect", fake_connect)
    db = Database(tmp_path / "locked.sqlite3")
    with pytest.raises(aiosqlite.OperationalError, match="locked"):
        await db.connect()
    assert closed and db.conn is None


async def test_sec17_sql_identifier_allowlists_and_parameterized_event_limits(db: Database) -> None:
    assert await db._column_exists("accounts", "identity_source") is True
    with pytest.raises(ValueError, match="unsupported table"):
        await db._column_exists("accounts; DROP TABLE accounts--", "id")
    scope = HistoryScope("acc-1", "testnet")
    with pytest.raises(ValueError, match="unsupported fact table"):
        await _insert_facts(db.conn, "evil_table", ("id",), [])
    with pytest.raises(ValueError, match="unsupported fact key columns"):
        await _insert_facts(db.conn, "follower_fills", ("bad_col",), [])
    with pytest.raises(ValueError, match="unsupported span column"):
        _bound_span([], [], "evil_col", 0, 100)
    ev = EventRepository(db)
    for coro in (
        ev.list_owned(scope, limit=0),
        ev.list_by_trade(scope, "t1", limit=-1),
        ev.list_feed_page(
            scope, kinds=None, high_water=None, last_occurred_at=None, last_seq=None, limit=0
        ),
    ):
        with pytest.raises(ValueError):
            await coro


async def test_sec02_notification_recipients_and_atomic_block_revoke_access(db: Database) -> None:
    for aid, ch in (("acc-1", "1"), ("acc-2", "2")):
        await AccountRepo(db).upsert(aid, "follower", aid, "0x" + ch * 40)
    users, outbox = TelegramUserRepo(db), NotificationOutboxRepo(db)
    await users.upsert(10, 10, account_id="acc-1")
    await users.upsert(20, 20, account_id="acc-2")
    await outbox.enqueue("k-10", 10, 10, "user.POSITION_CLOSED", "INFO", "hi", account_id="acc-1")
    await users.set_access_enabled(10, False)
    assert await users.notification_recipients(telegram_user_ids=[10]) == []
    r = await db.fetchone("SELECT status FROM notification_outbox WHERE event_key='k-10'")
    assert r is not None and r["status"] == "FAILED"

    await outbox.enqueue("k-20", 20, 20, "user.POSITION_CLOSED", "INFO", "hi", account_id="acc-2")
    assert await users.set_blocked(20, True) is True
    b = await users.get(20)
    assert (
        b is not None
        and (b["access_enabled"], b["notifications_enabled"]) == (0, 0)
        and b["blocked_at"]
    )
    assert await users.notification_recipients(telegram_user_ids=[20]) == []
    assert await users.set_blocked(20, False) is True
    u = await users.get(20)
    assert (
        u is not None
        and (u["access_enabled"], u["notifications_enabled"]) == (1, 1)
        and u["blocked_at"] is None
    )
    assert len(await users.notification_recipients(telegram_user_ids=[20])) == 1


async def test_sec14_access_request_queue_cap_allows_duplicate_blocks_overflow(
    db: Database,
) -> None:
    repo = TelegramAccessRequestRepo(db)
    r1, c1 = await repo.create_pending_result(
        101, 101, username=None, display_name=None, max_pending=2
    )
    r2, c2 = await repo.create_pending_result(
        102, 102, username=None, display_name=None, max_pending=2
    )
    assert c1 and c2 and r2["id"] != r1["id"]
    dup, dc = await repo.create_pending_result(
        101, 101, username=None, display_name=None, max_pending=2
    )
    assert dup["id"] == r1["id"] and not dc
    with pytest.raises(AccessRequestQueueFullError):
        await repo.create_pending_result(103, 103, username=None, display_name=None, max_pending=2)


async def test_seam_a_onboarding_attempts_algo_validation_and_aad_forward_compat(
    db: Database,
) -> None:
    key = b"\x22" * 32
    att = BuilderOnboardingAttempt(
        "pid-aad-1",
        77,
        "tg-77",
        "0x" + "a" * 40,
        "0x" + "b" * 40,
        "0x" + "c" * 64,
        {"nonce": 1},
        "PREPARED",
        2_000_000_000_000,
        2_500_000_000_000,
    )
    repo = BuilderOnboardingAttemptsRepo(db, key)
    await repo.save(att)
    raw = await db.fetchone(
        "SELECT algo FROM builder_onboarding_attempts WHERE telegram_user_id=77"
    )
    assert raw is not None and raw["algo"] == "AESGCM-v2"
    v2 = await repo.get_by_user_id(77)
    assert (
        v2 is not None
        and v2.pending_id == "pid-aad-1"
        and v2.signer_private_key == att.signer_private_key
    )

    upd = "UPDATE builder_onboarding_attempts SET {} WHERE telegram_user_id=77"
    await db.execute_write(upd.format("pending_id='pid-swapped'"))
    with pytest.raises(InvalidTag):
        await repo.get_by_user_id(77)
    await repo.save(att)
    await db.execute_write(upd.format("telegram_user_id=78"))
    with pytest.raises(InvalidTag):
        await repo.get_by_user_id(78)
    await db.execute_write("DELETE FROM builder_onboarding_attempts")
    await repo.save(att)
    await db.execute_write(upd.format("algo='PLAINTEXT'"))
    with pytest.raises(ValueError, match="unsupported"):
        await repo.get_by_user_id(77)
    await db.execute_write(upd.format("algo='AESGCM-v2', encrypted_payload=?"), (b"\x00" * 16,))
    with pytest.raises(ValueError, match="truncated"):
        await repo.get_by_user_id(77)
    blob = crypto_mod.encrypt(
        key,
        json.dumps({"signer_private_key": att.signer_private_key, "params": att.params}).encode(),
    )
    await db.execute_write(upd.format("algo='AESGCM-v1', encrypted_payload=?"), (blob,))
    v1 = await repo.get_by_user_id(77)
    assert v1 is not None and v1.signer_private_key == att.signer_private_key


async def test_coverage_complete_and_reset_account(db: Database) -> None:
    for aid, ch in (("acc-1", "1"), ("acc-2", "2")):
        await AccountRepo(db).upsert(aid, "follower", aid, "0x" + ch * 40)
    hist = HistoryRepository(db)
    s1, s2 = HistoryScope("acc-1", "testnet"), HistoryScope("acc-2", "testnet")
    assert not await hist.coverage_complete(s1)
    w1, w2, w3 = Window(1_000, 2_000), Window(2_000, 3_000), Window(50_000, 60_000)
    await hist.commit_fills(s1, "SOLUSDT", w1, WindowRead((), (w1,), (), (), 1), checked_at=2_000)
    assert await hist.coverage_complete(s1) and await hist.coverage_complete(s1, symbol="SOLUSDT")
    assert not await hist.coverage_complete(s1, required_symbols=("SOLUSDT", "ETHUSDT"))
    await hist.commit_fills(s1, "SOLUSDT", w2, WindowRead((), (w2,), (), (), 1), checked_at=3_000)
    assert await hist.coverage_complete(s1, symbol="SOLUSDT")
    f = make_fill(1, "BUY", "1", "100", symbol="SOLUSDT", commission="0.01", time=55_000)
    await hist.commit_fills(
        s1, "SOLUSDT", w3, WindowRead((f,), (w3,), (), (), 1), checked_at=60_000
    )
    assert not await hist.coverage_complete(s1, symbol="SOLUSDT")
    await hist.commit_fills(s2, "SOLUSDT", w1, WindowRead((), (w1,), (), (), 1), checked_at=2_000)
    await hist.reset_account("acc-1")
    assert (
        not await hist.coverage_complete(s1)
        and await hist.fills(s1, "SOLUSDT", Span(0, 100_000)) == []
    )
    assert await hist.coverage_complete(s2, symbol="SOLUSDT")
