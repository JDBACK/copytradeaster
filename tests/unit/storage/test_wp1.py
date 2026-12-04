import asyncio
import sqlite3
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest
from eth_account import Account

from copytradeaster.credentials.service import SqliteCredentials
from copytradeaster.domain.models import RiskPolicy
from copytradeaster.storage.database import (
    CASEFOLD_ADDRESS_INDEX_VERSION,
    MIGRATIONS,
    Database,
    MigrationConflictError,
)
from copytradeaster.storage.repositories import (
    AccountRepo,
    NotificationOutboxRepo,
    OwnershipConflictError,
    SettingsRepo,
    TelegramAccessRequestRepo,
    TelegramUserRepo,
)
from tests.support.factories import make_agent_validation
from tests.unit.storage.conftest import apply_through, schema_names


async def test_stage1_database_gets_only_append_only_wp1_migrations(tmp_path: Path):
    s1 = next(i for i, s in enumerate(MIGRATIONS) if "TABLE telegram_users" in s)
    assert s1 > 0
    async with Database(tmp_path / "stage1.sqlite3") as db:
        await apply_through(db, s1 - 1)
        assert await db.migrate() == len(MIGRATIONS) - s1
        tables, indexes = await schema_names(db)
        assert {
            "telegram_users",
            "agent_validations",
            "notification_outbox",
            "telegram_access_requests",
        } <= tables
        assert {
            "idx_accounts_user_address_lower",
            "idx_notification_outbox_status_available",
            "idx_telegram_access_requests_pending_user",
        } <= indexes
        assert await db.migrate() == 0


async def test_stage1_case_variant_addresses_fail_with_actionable_migration_error(tmp_path: Path):
    async with Database(tmp_path / "legacy-dup.sqlite3") as db:
        await apply_through(db, CASEFOLD_ADDRESS_INDEX_VERSION - 1)
        await db.conn.execute(
            "INSERT INTO accounts(id, role, label, user_address) VALUES "
            "('copy-a','follower','copy-a','0xAbCd'), ('copy-b','follower','copy-b','0xabcd')"
        )
        await db.conn.commit()
        with pytest.raises(MigrationConflictError, match="copy-a,copy-b"):
            await db.migrate()


async def test_explicit_transaction_closes_begin_cursor(db, monkeypatch):
    orig, closed = db.conn.execute, []

    async def execute(sql, params=()):
        cur = await orig(sql, params)
        if str(sql).startswith("BEGIN"):
            orig_close = cur.close

            async def close():
                closed.append(str(sql))
                await orig_close()

            cur.close = close
        return cur

    monkeypatch.setattr(db.conn, "execute", execute)
    async with db.transaction():
        pass
    assert closed == ["BEGIN IMMEDIATE"]


async def test_lower_address_unique_constraint_is_case_insensitive(db):
    await AccountRepo(db).upsert("a1", "follower", "a1", "0xAbCd")
    with pytest.raises(sqlite3.IntegrityError):
        await AccountRepo(db).upsert("a2", "follower", "a2", "0xabcd")


async def test_telegram_owner_accepts_only_existing_real_followers(db):
    accts, users = AccountRepo(db), TelegramUserRepo(db)
    for aid, role, addr, mode in (
        ("follower", "follower", "0xfeed", "REAL"),
        ("follower2", "follower", "0xfade", "REAL"),
        ("follower3", "follower", "0xf00d", "REAL"),
        ("master", "master", "0xbeef", "REAL"),
        ("shadow", "follower", "0xcafe", "SHADOW"),
    ):
        await accts.upsert(aid, role, aid, addr, execution_mode=mode)
    await users.upsert(1, 10, account_id="follower")
    for uid, bad in ((2, "master"), (3, "shadow"), (4, "missing")):
        with pytest.raises(OwnershipConflictError):
            await users.upsert(uid, uid * 10, account_id=bad)
    await users.upsert(5, 50)
    with pytest.raises(OwnershipConflictError):
        await users.set_account(5, "master")
    assert await users.set_account(5, "follower2")
    await users.upsert(6, 60, role="ADMIN")
    assert await users.set_account(6, "follower3")
    o = await users.get(6)
    assert (o["role"], o["account_id"], o["access_enabled"]) == ("ADMIN", "follower3", 1)
    assert await users.set_access_enabled(6, False) and (await users.get(6))["access_enabled"] == 0


async def test_policy_patch_preserves_unspecified_fields(db):
    await AccountRepo(db).upsert("a1", "follower", "a1", "0xabc")
    st = SettingsRepo(db)
    await st.upsert_policy(
        RiskPolicy("0.035", 7, "0.004", True, True), "a1", risk_base="wallet_equity"
    )
    assert await st.patch_policy("a1", allow_new_entries=False) == RiskPolicy(
        "0.035", 7, "0.004", True, False
    )
    r = await db.fetchone("SELECT * FROM copy_settings WHERE account_id='a1'")
    assert (r["risk_base"], r["max_leverage"], r["max_entry_deviation_pct"]) == (
        "wallet_equity",
        7,
        "0.004",
    )


async def test_access_request_approval_is_atomic_idempotent_and_preserves_owner(db):
    await AccountRepo(db).upsert("owned", "follower", "owned", "0x1234")
    users, reqs = TelegramUserRepo(db), TelegramAccessRequestRepo(db)
    await users.upsert(
        51, 510, account_id="owned", notifications_enabled=False, access_enabled=False
    )
    p = await reqs.create_pending(51, 510, username="second_account", display_name="Second Account")
    row, created = await reqs.create_pending_result(
        51, 510, username="ignored", display_name="Ignored"
    )
    dup = await reqs.create_pending(51, 510, username="ignored", display_name="Ignored")
    assert dup["id"] == row["id"] == p["id"] and not created and await reqs.pending_count() == 1
    app_r, ch = await reqs.decide(p["id"], 100, approve=True)
    rep_r, rep_ch = await reqs.decide(p["id"], 100, approve=False)
    o = await users.get(51)
    assert ch and not rep_ch and app_r["status"] == rep_r["status"] == "APPROVED"
    assert (o["account_id"], o["role"], o["notifications_enabled"], o["access_enabled"]) == (
        "owned",
        "USER",
        0,
        1,
    )
    assert await reqs.pending_count() == 0


async def test_access_request_rejection_does_not_create_user_and_race_decides_once(db):
    reqs = TelegramAccessRequestRepo(db)
    r1 = await reqs.create_pending(61, 610, username=None, display_name=None)
    rej, ch = await reqs.decide(r1["id"], 100, approve=False)
    assert ch and rej["status"] == "REJECTED" and await TelegramUserRepo(db).get(61) is None
    r2 = await reqs.create_pending(61, 610, username=None, display_name=None)
    res = await asyncio.gather(
        reqs.decide(r2["id"], 100, approve=True), reqs.decide(r2["id"], 100, approve=False)
    )
    assert sum(c for _, c in res) == 1 and len({str(r["status"]) for r, _ in res}) == 1


async def test_telegram_owner_relation_is_unique_under_concurrent_commits(db):
    signer, svc = "0x" + "33" * 32, SqliteCredentials(db, bytes(range(32)))
    val = make_agent_validation(
        signer=Account.from_key(signer).address,
        ip_whitelist="192.0.2.1",
        checked_at="2026-08-23T00:00:00+00:00",
    )
    res = await asyncio.gather(
        svc.commit_onboarding("a1", "0x" + "aa" * 20, signer, "follower", "a1", 501, 9001, val),
        svc.commit_onboarding("a2", "0x" + "bb" * 20, signer, "follower", "a2", 501, 9001, val),
        return_exceptions=True,
    )
    assert (
        sum(r is None for r in res) == 1
        and sum(isinstance(r, OwnershipConflictError) for r in res) == 1
    )
    assert len(await AccountRepo(db).get_all(role="follower")) == 1
    o = await TelegramUserRepo(db).get(501)
    assert o is not None and o["account_id"] in {"a1", "a2"}


async def test_outbox_enqueue_claim_lease_recovery_and_bounded_retry(db):
    await AccountRepo(db).upsert("a1", "follower", "a1", "0xabc")
    await TelegramUserRepo(db).upsert(telegram_user_id=1, chat_id=10)
    ob, base = NotificationOutboxRepo(db), datetime(2026, 8, 23, 12, 0, tzinfo=UTC)
    rid = await ob.enqueue(
        "event-1", 1, 10, "STATUS", "INFO", "hello", account_id="a1", available_at=base
    )
    assert (
        await ob.enqueue(
            "event-1", 1, 10, "STATUS", "INFO", "dup", account_id="a1", available_at=base
        )
        == rid
    )
    c1 = await ob.claim_one("worker-1", now=base, lease_seconds=30)
    assert c1 is not None and c1["status"] == "SENDING" and c1["attempts"] == 1
    assert await ob.claim_one("worker-2", now=base) is None
    after = base + timedelta(seconds=31)
    assert await ob.recover_expired(after) == 1
    c2 = await ob.claim_one("worker-2", now=after, lease_seconds=30)
    assert c2 is not None and c2["attempts"] == 2
    assert await ob.retry(
        rid, "bad gateway", available_at=after, max_attempts=2, worker_id="worker-2"
    )
    final = await ob.get(rid)
    assert final["status"] == "FAILED" and final["last_error"] == "bad gateway"
