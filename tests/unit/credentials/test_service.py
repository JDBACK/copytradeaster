import json

import pytest
from cryptography.exceptions import InvalidTag
from eth_account import Account

from copytradeaster.credentials import crypto
from copytradeaster.credentials.service import SqliteCredentials, credentials_aad
from copytradeaster.storage.repositories import AccountRepo
from tests.support.factories import TEST_KEY, TEST_MAIN_KEY, TEST_USER_ADDR

KEY32, WRONG_KEY = bytes(range(32)), bytes(range(32, 64))
SIGNER_KEY, MAIN_KEY, USER = TEST_KEY, TEST_MAIN_KEY, TEST_USER_ADDR


async def test_import_then_private_key_roundtrip(db):
    svc = SqliteCredentials(db, KEY32)
    await svc.import_identity(
        "copyc1", USER, SIGNER_KEY, "follower", "copyc1", main_private_key_hex=MAIN_KEY
    )
    assert svc.private_key("copyc1") == SIGNER_KEY and svc.main_private_key("copyc1") == MAIN_KEY
    assert svc.has_main_key("copyc1") and svc.account_ids(role="follower") == ["copyc1"]
    ident = svc.identity("copyc1")
    assert (ident.user, ident.signer, ident.chain_id) == (
        USER,
        Account.from_key(SIGNER_KEY).address,
        714,
    )


async def test_import_without_main_key(db):
    svc = SqliteCredentials(db, KEY32)
    await svc.import_identity("copyc2", USER, SIGNER_KEY, "follower", "copyc2")
    assert svc.main_private_key("copyc2") is None and not svc.has_main_key("copyc2")


async def test_load_from_db_after_reimport(db):
    await SqliteCredentials(db, KEY32).import_identity("main", USER, SIGNER_KEY, "master", "main")
    svc2 = SqliteCredentials(db, KEY32)
    assert svc2.account_ids() == []
    await svc2.load()
    assert svc2.private_key("main") == SIGNER_KEY and svc2.identity("main").chain_id == 714


async def test_wrong_master_key_raises_invalid_tag(db):
    await SqliteCredentials(db, KEY32).import_identity(
        "copyc1", USER, SIGNER_KEY, "follower", "copyc1"
    )
    with pytest.raises(InvalidTag):
        await SqliteCredentials(db, WRONG_KEY).load()


async def test_blob_is_encrypted_json(db):
    await AccountRepo(db).upsert("x", "follower", "x", "0xu")
    await SqliteCredentials(db, KEY32).import_identity(
        "copyc1", USER, SIGNER_KEY, "follower", "copyc1"
    )
    row = await db.fetchone(
        "SELECT encrypted, algo FROM credentials WHERE account_id=?", ("copyc1",)
    )
    raw = bytes(row["encrypted"])
    assert row["algo"] == "AESGCM-v2" and SIGNER_KEY.encode() not in raw
    with pytest.raises((UnicodeDecodeError, json.JSONDecodeError)):
        json.loads(raw)
    with pytest.raises(InvalidTag):
        crypto.decrypt(KEY32, raw)
    assert (
        json.loads(crypto.decrypt(KEY32, raw, aad=credentials_aad("copyc1")))["signer_key"]
        == SIGNER_KEY
    )


async def test_identity_unknown_account(db):
    with pytest.raises(KeyError):
        SqliteCredentials(db, KEY32).identity("ghost")


async def test_trading_chain_configurable(db):
    svc = SqliteCredentials(db, KEY32, trading_chain_id=714)
    await svc.import_identity("copyc1", USER, SIGNER_KEY, "follower", "copyc1")
    assert svc.identity("copyc1").chain_id == 714
    svc_main = SqliteCredentials(db, KEY32, trading_chain_id=1666)
    await svc_main.load()
    assert svc_main.identity("copyc1").chain_id == 1666


async def test_AccountRepo_upsert_helper(db):
    await AccountRepo(db).upsert("x", "follower", "x", "0xu")
    assert await db.fetchone("SELECT * FROM accounts WHERE id='x'") is not None
