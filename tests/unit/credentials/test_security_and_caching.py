"""Regression tests for SEC-08 (AESGCM-v2 AAD, truncation, v1 fallback) & S3 signer cache."""

from __future__ import annotations

import json
from pathlib import Path

import pytest
from cryptography.exceptions import InvalidTag
from eth_account import Account

from copytradeaster.credentials import crypto
from copytradeaster.credentials.service import (
    ALGO_V1,
    ALGO_V2,
    SqliteCredentials,
    credentials_aad,
)
from copytradeaster.storage.database import Database

KEY32 = bytes(range(32))
SIGNER_KEY = "0x" + "33" * 32
USER_A = "0x" + "aa" * 20
USER_B = "0x" + "bb" * 20


@pytest.fixture
async def db(tmp_path: Path):
    d = Database(tmp_path / "cred_sec.sqlite3")
    await d.connect()
    await d.migrate()
    yield d
    await d.close()


class TestSec08CryptoAndAad:
    def test_encrypt_decrypt_aad_binding_and_truncation_guard(self):
        blob = crypto.encrypt(KEY32, b"payload", aad=b"account:a1")
        assert crypto.decrypt(KEY32, blob, aad=b"account:a1") == b"payload"
        with pytest.raises(InvalidTag):
            crypto.decrypt(KEY32, blob, aad=b"account:a2")
        with pytest.raises(InvalidTag):
            crypto.decrypt(KEY32, blob, aad=None)
        with pytest.raises(ValueError, match="truncated"):
            crypto.decrypt(KEY32, b"short-27-bytes-xxxxxxxxxxxx")

    async def test_cross_account_ciphertext_swap_fails_load(self, db: Database):
        svc = SqliteCredentials(db, KEY32)
        await svc.import_identity("acct1", USER_A, SIGNER_KEY, "follower", "acct1")
        await svc.import_identity("acct2", USER_B, SIGNER_KEY, "follower", "acct2")

        row1 = await db.fetchone("SELECT encrypted, algo FROM credentials WHERE account_id='acct1'")
        assert row1["algo"] == ALGO_V2
        # Swap acct1's v2 ciphertext into acct2's row: AAD binds account_id!
        await db.execute(
            "UPDATE credentials SET encrypted=?, algo=? WHERE account_id='acct2'",
            (bytes(row1["encrypted"]), ALGO_V2),
        )
        fresh = SqliteCredentials(db, KEY32)
        with pytest.raises(InvalidTag):
            await fresh.load()

    async def test_legacy_v1_fallback_and_unknown_algo_fail_closed(self, db: Database):
        svc = SqliteCredentials(db, KEY32)
        await svc.import_identity("legacy1", USER_A, SIGNER_KEY, "follower", "legacy1")
        v1_blob = crypto.encrypt(
            KEY32,
            json.dumps({"signer_key": SIGNER_KEY, "main_key": None}).encode(),
        )
        await db.execute(
            "UPDATE credentials SET encrypted=?, algo=? WHERE account_id='legacy1'",
            (v1_blob, ALGO_V1),
        )
        fresh = SqliteCredentials(db, KEY32)
        await fresh.load()
        assert fresh.private_key("legacy1") == SIGNER_KEY
        assert fresh.identity("legacy1").signer == Account.from_key(SIGNER_KEY).address

        await db.execute(
            "UPDATE credentials SET algo=? WHERE account_id='legacy1'",
            ("AESGCM-v99",),
        )
        fresh_bad = SqliteCredentials(db, KEY32)
        with pytest.raises(ValueError, match="unsupported credential algo"):
            await fresh_bad.load()

    def test_credentials_aad_is_account_scoped(self):
        assert credentials_aad("a1") != credentials_aad("a2")


class TestS3SignerAddressCache:
    async def test_identity_uses_cached_signer_address_without_secp256k1_derivation(
        self, db: Database, monkeypatch
    ):
        svc = SqliteCredentials(db, KEY32)
        await svc.import_identity("copyc1", USER_A, SIGNER_KEY, "follower", "copyc1")
        loaded = SqliteCredentials(db, KEY32)
        await loaded.load()

        expected_signer = Account.from_key(SIGNER_KEY).address

        def forbid_from_key(*_args, **_kwargs):
            raise AssertionError("Account.from_key must not run on identity() hot path")

        monkeypatch.setattr(Account, "from_key", forbid_from_key)
        for _ in range(10):
            ident = loaded.identity("copyc1")
            assert ident.signer == expected_signer
