import asyncio
import json

import pytest
from eth_account import Account

from copytradeaster.credentials import crypto
from copytradeaster.credentials import service as svc_mod
from copytradeaster.credentials.service import SqliteCredentials, credentials_aad
from copytradeaster.domain.models import RiskPolicy
from copytradeaster.storage.database import Database
from copytradeaster.storage.repositories import OwnershipConflictError, SettingsRepo
from tests.support.factories import TEST_KEY, TEST_MAIN_KEY, TEST_USER_ADDR, make_agent_validation

KEY32, SIGNER_KEY, NEW_SIGNER_KEY, USER = bytes(range(32)), TEST_KEY, TEST_MAIN_KEY, TEST_USER_ADDR


def _val(skey: str = SIGNER_KEY):
    return make_agent_validation(
        signer=Account.from_key(skey).address,
        ip_whitelist="192.0.2.1",
        checked_at="2026-08-23T00:00:00+00:00",
    )


async def test_atomic_onboarding_writes_paused_policy_owner_and_validation(db):
    creds = SqliteCredentials(db, KEY32)
    await creds.commit_onboarding(
        "copyc1", USER, SIGNER_KEY, "follower", "copyc1", 100, 200, _val()
    )
    acct = await db.fetchone("SELECT * FROM accounts WHERE id='copyc1'")
    pol = await db.fetchone("SELECT * FROM copy_settings WHERE account_id='copyc1'")
    owner = await db.fetchone("SELECT * FROM telegram_users WHERE telegram_user_id=100")
    chk = await db.fetchone("SELECT * FROM agent_validations WHERE account_id='copyc1'")
    assert acct["enabled"] == 1 and pol["allow_new_entries"] == 0 and pol["enabled"] == 1
    assert owner["account_id"] == "copyc1" and creds.private_key("copyc1") == SIGNER_KEY
    assert chk["signer_address"].casefold() == Account.from_key(SIGNER_KEY).address.casefold()


async def test_concurrent_direct_commits_same_enabled_account_have_one_winner(db):
    creds, user2 = SqliteCredentials(db, KEY32), "0x" + "bb" * 20
    async with Database(db.path) as db2:
        await db2.migrate()
        creds2 = SqliteCredentials(db2, KEY32)
        res = await asyncio.gather(
            creds.commit_onboarding(
                "tg-200", USER, SIGNER_KEY, "follower", "tg-200", 200, 300, _val()
            ),
            creds2.commit_onboarding(
                "tg-200",
                user2,
                NEW_SIGNER_KEY,
                "follower",
                "tg-200",
                200,
                301,
                _val(NEW_SIGNER_KEY),
            ),
            return_exceptions=True,
        )
        assert (
            sum(r is None for r in res) == 1
            and sum(isinstance(r, OwnershipConflictError) for r in res) == 1
        )
        acct = await db.fetchone("SELECT enabled, user_address FROM accounts WHERE id='tg-200'")
        owner = await db.fetchone("SELECT chat_id FROM telegram_users WHERE telegram_user_id=200")
        blob = await db.fetchone("SELECT encrypted FROM credentials WHERE account_id='tg-200'")
        pl = json.loads(
            crypto.decrypt(KEY32, bytes(blob["encrypted"]), aad=credentials_aad("tg-200"))
        )
        assert acct["enabled"] == 1 and acct["user_address"] in {USER, user2}
        assert owner["chat_id"] in {300, 301} and pl["signer_key"] in {SIGNER_KEY, NEW_SIGNER_KEY}


async def test_injected_failure_rolls_back_all_atomic_rows_and_cache(db, monkeypatch):
    creds, real_exec = SqliteCredentials(db, KEY32), svc_mod._conn_execute

    async def fail_cred(conn, sql, params=()):
        if sql.startswith("INSERT INTO credentials"):
            raise RuntimeError("injected credential write failure")
        return await real_exec(conn, sql, params)

    monkeypatch.setattr(svc_mod, "_conn_execute", fail_cred)
    with pytest.raises(RuntimeError, match="injected credential write failure"):
        await creds.commit_onboarding(
            "copyc1", USER, SIGNER_KEY, "follower", "copyc1", 100, 200, _val()
        )
    tables = (
        "accounts WHERE id='copyc1'",
        "credentials WHERE account_id='copyc1'",
        "copy_settings WHERE account_id='copyc1'",
        "telegram_users WHERE telegram_user_id=100",
        "agent_validations WHERE account_id='copyc1'",
    )
    assert all([await db.fetchone(f"SELECT * FROM {t}") is None for t in tables])
    assert creds.account_ids() == []


async def test_replacement_failure_keeps_old_blob_and_cache(db, monkeypatch):
    creds, real_exec = SqliteCredentials(db, KEY32), svc_mod._conn_execute
    await creds.import_identity("copyc1", USER, SIGNER_KEY, "follower", "copyc1")
    old = await db.fetchone("SELECT encrypted FROM credentials WHERE account_id='copyc1'")

    async def fail_cred(conn, sql, params=()):
        if sql.startswith("INSERT INTO credentials"):
            raise RuntimeError("injected replacement failure")
        return await real_exec(conn, sql, params)

    monkeypatch.setattr(svc_mod, "_conn_execute", fail_cred)
    with pytest.raises(RuntimeError, match="injected replacement failure"):
        await creds.replace_identity(
            "copyc1", USER, NEW_SIGNER_KEY, "follower", "copyc1", _val(NEW_SIGNER_KEY)
        )
    new = await db.fetchone("SELECT encrypted FROM credentials WHERE account_id='copyc1'")
    assert (
        bytes(new["encrypted"]) == bytes(old["encrypted"])
        and creds.private_key("copyc1") == SIGNER_KEY
    )


async def test_account_credentials_repr_does_not_expose_private_keys(db):
    creds = SqliteCredentials(db, KEY32)
    await creds.import_identity(
        "copyc1", USER, SIGNER_KEY, "follower", "copyc1", main_private_key_hex=NEW_SIGNER_KEY
    )
    rendered = repr(creds._cache["copyc1"])
    assert SIGNER_KEY not in rendered and NEW_SIGNER_KEY not in rendered


async def test_disabled_real_account_with_deleted_blob_is_ignored_at_boot(db):
    await SqliteCredentials(db, KEY32).import_identity(
        "copyc1", USER, SIGNER_KEY, "follower", "copyc1"
    )
    await db.execute_write("UPDATE accounts SET enabled=0 WHERE id='copyc1'")
    await db.execute_write("DELETE FROM credentials WHERE account_id='copyc1'")
    fresh = SqliteCredentials(db, KEY32)
    await fresh.load()
    assert fresh.account_ids() == []
    assert (await db.fetchone("SELECT enabled FROM accounts WHERE id='copyc1'"))["enabled"] == 0


async def test_disconnect_is_atomic_and_retains_telegram_owner(db):
    creds = SqliteCredentials(db, KEY32)
    await creds.commit_onboarding(
        "tg-100", USER, SIGNER_KEY, "follower", "tg-100", 100, 200, _val()
    )
    await SettingsRepo(db).upsert_policy(
        RiskPolicy("0.035", 7, "0.004", True, True), "tg-100", risk_base="wallet_equity"
    )
    assert await creds.remove_identity("tg-100") and creds.account_ids() == []
    acct = await db.fetchone("SELECT enabled FROM accounts WHERE id='tg-100'")
    pol = await db.fetchone("SELECT * FROM copy_settings WHERE account_id='tg-100'")
    owner = await db.fetchone("SELECT * FROM telegram_users WHERE telegram_user_id=100")
    expect_pol = ("0.035", 7, "0.004", "wallet_equity")
    assert (acct["enabled"], pol["enabled"], pol["allow_new_entries"]) == (0, 0, 0)
    assert (
        pol["risk_percent"],
        pol["max_leverage"],
        pol["max_entry_deviation_pct"],
        pol["risk_base"],
    ) == expect_pol
    assert await db.fetchone("SELECT * FROM credentials WHERE account_id='tg-100'") is None
    assert await db.fetchone("SELECT * FROM agent_validations WHERE account_id='tg-100'") is None
    assert owner["account_id"] == "tg-100"

    await creds.commit_onboarding(
        "tg-100",
        "0x" + "bb" * 20,
        NEW_SIGNER_KEY,
        "follower",
        "tg-100",
        100,
        201,
        _val(NEW_SIGNER_KEY),
    )
    reassigned = await db.fetchone(
        "SELECT account_id, chat_id FROM telegram_users WHERE telegram_user_id=100"
    )
    acct = await db.fetchone("SELECT enabled, user_address FROM accounts WHERE id='tg-100'")
    pol = await db.fetchone("SELECT * FROM copy_settings WHERE account_id='tg-100'")
    assert (acct["enabled"], acct["user_address"]) == (1, "0x" + "bb" * 20)
    assert (pol["enabled"], pol["allow_new_entries"]) == (1, 0)
    assert (
        pol["risk_percent"],
        pol["max_leverage"],
        pol["max_entry_deviation_pct"],
        pol["risk_base"],
    ) == expect_pol
    assert (reassigned["account_id"], reassigned["chat_id"]) == ("tg-100", 201)
