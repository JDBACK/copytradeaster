"""Phase 2 Track 2 regression tests for storage security, lifecycle, and coverage."""

from __future__ import annotations

import json
import os
import stat
from pathlib import Path
from unittest.mock import AsyncMock

import aiosqlite
import pytest

from copytradeaster.aster.models import UserTradeDTO
from copytradeaster.history.reader import Span, Window, WindowRead
from copytradeaster.storage.database import Database
from copytradeaster.storage.events import EventRepository
from copytradeaster.storage.history import HistoryRepository, HistoryScope
from copytradeaster.storage.onboarding_repos import BuilderOnboardingAttemptsRepo
from copytradeaster.storage.repositories import (
    AccessRequestQueueFullError,
    AccountRepo,
    BuilderOnboardingAttempt,
    NotificationOutboxRepo,
    TelegramAccessRequestRepo,
    TelegramUserRepo,
)


async def test_database_async_context_manager_and_sec10_file_modes(tmp_path: Path) -> None:
    """B4 + SEC-10: async with closes DB unconditionally and enforces 0700/0600 modes."""
    nested_dir = tmp_path / "secure_data"
    db_path = nested_dir / "copytrade.sqlite3"
    async with Database(db_path) as db:
        await db.migrate()
        assert db.conn is not None
        dir_mode = stat.S_IMODE(os.stat(nested_dir).st_mode)
        db_mode = stat.S_IMODE(os.stat(db_path).st_mode)
        assert dir_mode == 0o700
        assert db_mode == 0o600
        for suffix in ("-wal", "-shm"):
            sidecar = Path(f"{db_path}{suffix}")
            if sidecar.exists():
                assert stat.S_IMODE(os.stat(sidecar).st_mode) == 0o600
    assert db.conn is None

    # Exception inside block still closes connection cleanly.
    with pytest.raises(RuntimeError, match="boom"):
        async with Database(db_path) as db_err:
            raise RuntimeError("boom")
    assert db_err.conn is None


async def test_database_connect_memory_skips_chmod_and_closes_on_pragma_failure(
    tmp_path: Path, monkeypatch
) -> None:
    """SEC-10 + B4: :memory: skips chmod; PRAGMA error closes conn so no thread leaks."""
    async with Database(":memory:") as mem_db:
        await mem_db.migrate()
        assert mem_db.conn is not None
    assert mem_db.conn is None

    closed = False

    class _FailingConn:
        row_factory = None

        async def execute(self, sql: str, *_args, **_kwargs):
            if "journal_mode" in sql:
                raise aiosqlite.OperationalError("database is locked")
            return AsyncMock(close=AsyncMock())

        async def close(self) -> None:
            nonlocal closed
            closed = True

    async def fake_connect(_path, **_kwargs):
        return _FailingConn()

    monkeypatch.setattr(aiosqlite, "connect", fake_connect)
    db = Database(tmp_path / "locked.sqlite3")
    with pytest.raises(aiosqlite.OperationalError, match="locked"):
        await db.connect()
    assert closed is True
    assert db.conn is None


async def test_sec17_sql_identifier_allowlists_and_parameterized_event_limits(
    tmp_path: Path,
) -> None:
    """SEC-17: non-allowlisted tables/columns fail closed and EventRepository validates limits."""
    from copytradeaster.storage.history import _bound_span, _insert_facts

    async with Database(tmp_path / "sec17.sqlite3") as db:
        await db.migrate()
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

        events = EventRepository(db)
        with pytest.raises(ValueError):
            await events.list_owned(scope, limit=0)
        with pytest.raises(ValueError):
            await events.list_by_trade(scope, "t1", limit=-1)
        with pytest.raises(ValueError):
            await events.list_feed_page(
                scope,
                kinds=None,
                high_water=None,
                last_occurred_at=None,
                last_seq=None,
                limit=0,
            )


async def test_sec02_notification_recipients_and_atomic_block_revoke_access(
    tmp_path: Path,
) -> None:
    """SEC-02: notification_recipients requires access_enabled=1; set_blocked revokes atomically."""
    async with Database(tmp_path / "sec02.sqlite3") as db:
        await db.migrate()
        await AccountRepo(db).upsert("acc-1", "follower", "acc-1", "0x" + "1" * 40)
        await AccountRepo(db).upsert("acc-2", "follower", "acc-2", "0x" + "2" * 40)
        users = TelegramUserRepo(db)
        outbox = NotificationOutboxRepo(db)
        await users.upsert(10, 10, account_id="acc-1")
        await users.upsert(20, 20, account_id="acc-2")
        await outbox.enqueue(
            "k-10", 10, 10, "user.POSITION_CLOSED", "INFO", "hi", account_id="acc-1"
        )

        # Revoking access_enabled=0 excludes user 10 from recipients & fails pending outbox.
        await users.set_access_enabled(10, False)
        assert await users.notification_recipients(telegram_user_ids=[10]) == []
        row_outbox = await db.fetchone(
            "SELECT status, last_error FROM notification_outbox WHERE event_key='k-10'"
        )
        assert row_outbox is not None and row_outbox["status"] == "FAILED"

        # Atomic set_blocked sets access_enabled=0 + notifications_enabled=0 + blocked_at.
        await outbox.enqueue(
            "k-20", 20, 20, "user.POSITION_CLOSED", "INFO", "hi", account_id="acc-2"
        )
        assert await users.set_blocked(20, True) is True
        blocked_row = await users.get(20)
        assert blocked_row is not None
        assert blocked_row["access_enabled"] == 0
        assert blocked_row["notifications_enabled"] == 0
        assert blocked_row["blocked_at"] is not None
        assert await users.notification_recipients(telegram_user_ids=[20]) == []

        assert await users.set_blocked(20, False) is True
        unblocked_row = await users.get(20)
        assert unblocked_row is not None
        assert unblocked_row["access_enabled"] == 1
        assert unblocked_row["notifications_enabled"] == 1
        assert unblocked_row["blocked_at"] is None
        assert len(await users.notification_recipients(telegram_user_ids=[20])) == 1


async def test_sec14_access_request_queue_cap_allows_duplicate_blocks_overflow(
    tmp_path: Path,
) -> None:
    """SEC-14: pending queue cap rejects new users beyond max_pending while keeping idempotency."""
    async with Database(tmp_path / "sec14.sqlite3") as db:
        await db.migrate()
        repo = TelegramAccessRequestRepo(db)
        row1, created1 = await repo.create_pending_result(
            101, 101, username=None, display_name=None, max_pending=2
        )
        row2, created2 = await repo.create_pending_result(
            102, 102, username=None, display_name=None, max_pending=2
        )
        assert created1 is True and created2 is True
        # Existing pending user stays idempotent even at cap.
        dup, dup_created = await repo.create_pending_result(
            101, 101, username=None, display_name=None, max_pending=2
        )
        assert dup["id"] == row1["id"] and dup_created is False
        # Distinct 3rd user rejected with AccessRequestQueueFullError.
        with pytest.raises(AccessRequestQueueFullError):
            await repo.create_pending_result(
                103, 103, username=None, display_name=None, max_pending=2
            )
        assert row2["id"] != row1["id"]


async def test_seam_a_onboarding_attempts_algo_validation_and_aad_forward_compat(
    tmp_path: Path,
) -> None:
    """Seam A (SEC-08): AESGCM-v2 with AAD binding, v1 read fallback, fail-closed checks."""
    from cryptography.exceptions import InvalidTag

    from copytradeaster.credentials import crypto as crypto_mod

    key = b"\x22" * 32
    attempt = BuilderOnboardingAttempt(
        pending_id="pid-aad-1",
        telegram_user_id=77,
        account_id="tg-77",
        user_address="0x" + "a" * 40,
        signer_address="0x" + "b" * 40,
        signer_private_key="0x" + "c" * 64,
        params={"nonce": 1},
        state="PREPARED",
        approval_deadline_ms=2_000_000_000_000,
        agent_expires_at_ms=2_500_000_000_000,
    )

    async with Database(tmp_path / "seam_a.sqlite3") as db:
        await db.migrate()
        repo = BuilderOnboardingAttemptsRepo(db, key)

        # Direct AESGCM-v2 write with AAD using real credentials.crypto.
        await repo.save(attempt)
        raw = await db.fetchone(
            "SELECT algo, encrypted_payload FROM builder_onboarding_attempts "
            "WHERE telegram_user_id=77"
        )
        assert raw is not None and raw["algo"] == "AESGCM-v2"
        loaded_v2 = await repo.get_by_user_id(77)
        assert loaded_v2 is not None and loaded_v2.pending_id == "pid-aad-1"
        assert loaded_v2.signer_private_key == attempt.signer_private_key

        # Tampering pending_id breaks AAD authentication tag.
        await db.execute_write(
            "UPDATE builder_onboarding_attempts SET pending_id='pid-swapped' "
            "WHERE telegram_user_id=77"
        )
        with pytest.raises(InvalidTag):
            await repo.get_by_user_id(77)

        # Tampering telegram_user_id breaks AAD authentication tag.
        await repo.save(attempt)
        await db.execute_write(
            "UPDATE builder_onboarding_attempts SET telegram_user_id=78 WHERE telegram_user_id=77"
        )
        with pytest.raises(InvalidTag):
            await repo.get_by_user_id(78)

        # Unknown algo fails closed.
        await db.execute_write("DELETE FROM builder_onboarding_attempts")
        await repo.save(attempt)
        await db.execute_write(
            "UPDATE builder_onboarding_attempts SET algo='PLAINTEXT' WHERE telegram_user_id=77"
        )
        with pytest.raises(ValueError, match="unsupported"):
            await repo.get_by_user_id(77)

        # Truncated ciphertext (<28B) fails closed.
        await db.execute_write(
            "UPDATE builder_onboarding_attempts SET algo='AESGCM-v2', encrypted_payload=? "
            "WHERE telegram_user_id=77",
            (b"\x00" * 16,),
        )
        with pytest.raises(ValueError, match="truncated"):
            await repo.get_by_user_id(77)

        # Legacy AESGCM-v1 row (no AAD) still decrypts via transition fallback.
        legacy_blob = crypto_mod.encrypt(
            key,
            json.dumps(
                {"signer_private_key": attempt.signer_private_key, "params": attempt.params}
            ).encode("utf-8"),
        )
        await db.execute_write(
            "UPDATE builder_onboarding_attempts SET algo='AESGCM-v1', encrypted_payload=? "
            "WHERE telegram_user_id=77",
            (legacy_blob,),
        )
        loaded_v1 = await repo.get_by_user_id(77)
        assert loaded_v1 is not None and loaded_v1.signer_private_key == attempt.signer_private_key


async def test_coverage_complete_and_reset_account(tmp_path: Path) -> None:
    """P0-NET-PNL + B1: real contiguous coverage_complete and account-scoped history reset."""
    async with Database(tmp_path / "cov.sqlite3") as db:
        await db.migrate()
        await AccountRepo(db).upsert("acc-1", "follower", "acc-1", "0x" + "1" * 40)
        await AccountRepo(db).upsert("acc-2", "follower", "acc-2", "0x" + "2" * 40)
        history = HistoryRepository(db)
        scope1 = HistoryScope("acc-1", "testnet")
        scope2 = HistoryScope("acc-2", "testnet")

        # Empty -> False
        assert await history.coverage_complete(scope1) is False

        # Single complete window -> True
        w1 = Window(1_000, 2_000)
        await history.commit_fills(
            scope1, "SOLUSDT", w1, WindowRead((), (w1,), (), (), 1), checked_at=2_000
        )
        assert await history.coverage_complete(scope1) is True
        assert await history.coverage_complete(scope1, symbol="SOLUSDT") is True
        assert (
            await history.coverage_complete(scope1, required_symbols=("SOLUSDT", "ETHUSDT"))
            is False
        )

        # Adjacent contiguous window -> still True
        w2 = Window(2_000, 3_000)
        await history.commit_fills(
            scope1, "SOLUSDT", w2, WindowRead((), (w2,), (), (), 1), checked_at=3_000
        )
        assert await history.coverage_complete(scope1, symbol="SOLUSDT") is True

        # Disjoint hiatus window -> False!
        w3 = Window(50_000, 60_000)
        fill = UserTradeDTO(
            id=1,
            orderId=1,
            symbol="SOLUSDT",
            side="BUY",
            positionSide="BOTH",
            qty="1",
            price="100",
            quoteQty="100",
            realizedPnl="0",
            commission="0.01",
            commissionAsset="USDT",
            time=55_000,
        )
        await history.commit_fills(
            scope1, "SOLUSDT", w3, WindowRead((fill,), (w3,), (), (), 1), checked_at=60_000
        )
        assert await history.coverage_complete(scope1, symbol="SOLUSDT") is False

        # Resetting acc-1 clears acc-1 history while preserving acc-2.
        await history.commit_fills(
            scope2, "SOLUSDT", w1, WindowRead((), (w1,), (), (), 1), checked_at=2_000
        )
        await history.reset_account("acc-1")
        assert await history.coverage_complete(scope1) is False
        assert await history.fills(scope1, "SOLUSDT", Span(0, 100_000)) == []
        assert await history.coverage_complete(scope2, symbol="SOLUSDT") is True
