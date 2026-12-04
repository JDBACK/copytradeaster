"""P2.6 credential lifecycle regression tests: Builder proof durability."""

from __future__ import annotations

from eth_account import Account

from copytradeaster.credentials.service import SqliteCredentials
from copytradeaster.domain.models import RiskPolicy
from copytradeaster.storage.database import Database
from copytradeaster.storage.repositories import SettingsRepo
from tests.support.factories import TEST_KEY, TEST_MAIN_KEY, TEST_USER_ADDR, make_agent_validation

KEY32, SIGNER_KEY, USER = bytes(range(32)), TEST_KEY, TEST_USER_ADDR
BUILDER = "0x2576e9E40A9280721CC15c57BA2F2E1C1c536EF8"


def _val(skey: str = SIGNER_KEY):
    return make_agent_validation(
        signer=Account.from_key(skey).address,
        ip_whitelist="192.0.2.1",
        checked_at="2026-09-03T00:00:00+00:00",
    )


async def _builder_commit(creds: SqliteCredentials) -> None:
    await creds.commit_onboarding(
        "tg-7",
        USER,
        SIGNER_KEY,
        "follower",
        "tg-7",
        owner_telegram_user_id=7,
        owner_chat_id=700,
        validation=_val(),
        identity_source="builder",
        builder_address=BUILDER,
        builder_name="copytradeaster",
        builder_max_fee_rate="0.0001",
        builder_agent_expires_at_ms=2_000_000_000_000,
        builder_verified_at="2026-09-03T12:00:00+00:00",
    )


async def test_builder_commit_persists_complete_snapshot(db: Database):
    await _builder_commit(SqliteCredentials(db, KEY32))
    acct = await db.fetchone("SELECT * FROM accounts WHERE id='tg-7'")
    assert acct is not None and acct["identity_source"] == "builder"
    assert (acct["builder_address"], acct["builder_name"], acct["builder_max_fee_rate"]) == (
        BUILDER,
        "copytradeaster",
        "0.0001",
    )
    assert acct["builder_agent_expires_at_ms"] == 2_000_000_000_000
    assert acct["builder_verified_at"] == "2026-09-03T12:00:00+00:00"
    assert await db.fetchone("SELECT * FROM credentials WHERE account_id='tg-7'") is not None
    assert await db.fetchone("SELECT * FROM agent_validations WHERE account_id='tg-7'") is not None


async def test_direct_commit_clears_builder_proof(db: Database):
    creds = SqliteCredentials(db, KEY32)
    await _builder_commit(creds)
    assert await creds.remove_identity("tg-7") is True
    await creds.commit_onboarding("tg-7", USER, SIGNER_KEY, "follower", "tg-7", 7, 700, _val())
    acct = await db.fetchone("SELECT * FROM accounts WHERE id='tg-7'")
    assert acct is not None and acct["identity_source"] == "direct"
    assert all(
        acct[k] is None
        for k in (
            "builder_address",
            "builder_name",
            "builder_max_fee_rate",
            "builder_agent_expires_at_ms",
            "builder_verified_at",
        )
    )


async def test_direct_replacement_clears_old_builder_proof(db: Database):
    creds = SqliteCredentials(db, KEY32)
    await _builder_commit(creds)
    await creds.replace_identity(
        "tg-7", USER, TEST_MAIN_KEY, "follower", "tg-7", _val(TEST_MAIN_KEY)
    )
    acct = await db.fetchone("SELECT * FROM accounts WHERE id='tg-7'")
    assert acct is not None and acct["identity_source"] == "direct"
    assert acct["builder_address"] is None and acct["builder_verified_at"] is None


async def test_disconnect_clears_proof_without_remote_revoke(db: Database):
    creds = SqliteCredentials(db, KEY32)
    await _builder_commit(creds)
    await SettingsRepo(db).upsert_policy(
        RiskPolicy("0.035", 7, "0.004", enabled=True, allow_new_entries=True),
        "tg-7",
        risk_base="wallet_equity",
    )
    assert await creds.remove_identity("tg-7") is True
    acct = await db.fetchone("SELECT * FROM accounts WHERE id='tg-7'")
    assert acct is not None and int(acct["enabled"]) == 0 and acct["identity_source"] == "direct"
    assert acct["builder_address"] is None and acct["builder_verified_at"] is None
    assert await db.fetchone("SELECT * FROM credentials WHERE account_id='tg-7'") is None
    assert await db.fetchone("SELECT * FROM agent_validations WHERE account_id='tg-7'") is None
    owner = await db.fetchone("SELECT * FROM telegram_users WHERE telegram_user_id=7")
    assert owner is not None and owner["account_id"] == "tg-7"
