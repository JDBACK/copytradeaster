"""SQLite-backed encrypted credential service implementing KeyProvider and IdentityProvider."""

from __future__ import annotations

import json
from collections.abc import Mapping
from dataclasses import dataclass, field
from typing import Any

from eth_account import Account

from copytradeaster.credentials import crypto, store
from copytradeaster.domain.coercion import now_utc_iso
from copytradeaster.domain.models import RiskPolicy, TradingIdentity
from copytradeaster.logging_utils import get_logger
from copytradeaster.storage.database import Database
from copytradeaster.storage.repositories import AgentValidation, _conn_execute, _conn_fetchone

log = get_logger(__name__)
ALGO_V1, ALGO_V2 = "AESGCM-v1", "AESGCM-v2"
_DISCONNECT_SQLS = (
    "UPDATE accounts SET enabled=0, identity_source='direct', builder_address=NULL, "
    "builder_name=NULL, builder_max_fee_rate=NULL, builder_agent_expires_at_ms=NULL, "
    "builder_verified_at=NULL WHERE id=?",
    "UPDATE copy_settings SET enabled=0, allow_new_entries=0 WHERE account_id=?",
    "DELETE FROM credentials WHERE account_id=?",
    "DELETE FROM agent_validations WHERE account_id=?",
)
_FAIL_OUTBOX = (
    "UPDATE notification_outbox SET status='FAILED', last_error='account_disconnected', "
    "lease_until=NULL, claimed_by=NULL, updated_at=? WHERE account_id=? AND status='PENDING'"
)


def credentials_aad(account_id: str) -> bytes:
    """Canonical AES-GCM associated data binding ciphertext to one account."""
    return f"copytradeaster:credentials:v2:{account_id}".encode()


@dataclass(slots=True)
class _AccountCreds:
    user_address: str
    signer_address: str
    signer_key: str = field(repr=False)
    main_key: str | None = field(default=None, repr=False)


def _validate_write(w: store.IdentityWrite, validation: object) -> None:
    if not w.account_id or not w.label or not w.user:
        raise ValueError("account_id, label and user address are required")
    if w.role not in {"master", "follower"}:
        raise ValueError(f"unsupported account role: {w.role!r}")
    if w.identity_source not in {"direct", "builder"}:
        raise ValueError("identity source must be direct or builder")
    addr, _, fee, exp, verified = w.builder
    if w.identity_source == "builder":
        if not addr or not fee or exp is None or not verified:
            raise ValueError("builder attestation snapshot is required")
    elif any(v is not None for v in w.builder):
        raise ValueError("direct identity must not carry a builder snapshot")
    if (w.owner_uid is None) != (w.owner_chat_id is None):
        raise ValueError("owner Telegram user and chat IDs must be supplied together")
    if w.owner_uid is not None and w.role != "follower":
        raise ValueError("only follower accounts may have a Telegram owner")
    if store.COMMIT_MODES[w.mode].require_validation and validation is None:
        raise ValueError("Agent validation is required for direct onboarding")


class SqliteCredentials:
    """Encrypted SQLite credential repository with a sync in-RAM cache warmed at boot."""

    def __init__(self, db: Database, key: bytes, trading_chain_id: int = 714) -> None:
        self._db, self._key, self._trading_chain_id = db, key, trading_chain_id
        self._cache: dict[str, _AccountCreds] = {}
        self._roles: dict[str, str] = {}
        self._loaded = False

    @property
    def encryption_key(self) -> bytes:
        return self._key

    async def load(self) -> None:
        """Warm caches from enabled REAL accounts (called once at boot)."""
        q_acct = (
            "SELECT id, role, user_address FROM accounts"
            " WHERE COALESCE(execution_mode, 'REAL')='REAL' AND enabled=1"
        )
        q_cred = "SELECT encrypted, algo FROM credentials WHERE account_id=?"
        next_cache, next_roles = {}, {}
        try:
            for row in await self._db.fetchall(q_acct):
                aid = str(row["id"])
                if (cred := await self._db.fetchone(q_cred, (aid,))) is None:
                    raise KeyError(f"no credentials for account {aid!r}")
                blob, algo = bytes(cred["encrypted"]), str(cred["algo"] or "")
                if algo not in (ALGO_V1, ALGO_V2):
                    raise ValueError(f"unsupported credential algo {algo!r} for account {aid!r}")
                # SEC-08: v2 binds AAD to account_id; v1 stays read-only fallback for legacy rows.
                aad = credentials_aad(aid) if algo == ALGO_V2 else None
                data = json.loads(crypto.decrypt(self._key, blob, aad=aad))
                sk = data["signer_key"]
                saddr = Account.from_key(sk).address
                user, mk = str(row["user_address"]), data.get("main_key")
                next_cache[aid], next_roles[aid] = (
                    _AccountCreds(user, saddr, sk, mk),
                    str(row["role"]),
                )
        except BaseException:
            self._cache, self._roles, self._loaded = {}, {}, False
            raise
        self._cache, self._roles, self._loaded = next_cache, next_roles, True
        log.info("credentials loaded: %d accounts", len(self._cache))

    async def import_identity(
        self,
        account_id: str,
        user: str,
        signer_private_key_hex: str,
        role: str,
        label: str,
        main_private_key_hex: str | None = None,
        *,
        owner_telegram_user_id: int | None = None,
        owner_chat_id: int | None = None,
        validation: AgentValidation | Mapping[str, Any] | None = None,
    ) -> None:
        """Import credentials atomically (CLI keeps unpaused default; Stage 2 starts paused)."""
        uid, cid = owner_telegram_user_id, owner_chat_id
        mode = "onboard" if (uid is not None or validation is not None) else "cli"
        w = store.IdentityWrite(account_id, user, role, label, mode, uid, cid)
        await self._commit(w, signer_private_key_hex, main_private_key_hex, validation)

    async def commit_onboarding(
        self,
        account_id: str,
        user: str,
        signer_private_key_hex: str,
        role: str,
        label: str,
        owner_telegram_user_id: int,
        owner_chat_id: int,
        validation: AgentValidation | Mapping[str, Any],
        main_private_key_hex: str | None = None,
        policy: RiskPolicy | None = None,
        *,
        identity_source: str = "direct",
        builder_address: str | None = None,
        builder_name: str | None = None,
        builder_max_fee_rate: str | None = None,
        builder_agent_expires_at_ms: int | None = None,
        builder_verified_at: str | None = None,
    ) -> None:
        """Atomically persist onboarded account, blob, paused policy, owner, and validation."""
        b = (builder_address, builder_name, builder_max_fee_rate, builder_agent_expires_at_ms)
        args = (account_id, user, role, label, "onboard", owner_telegram_user_id, owner_chat_id)
        w = store.IdentityWrite(*args, policy, identity_source, (*b, builder_verified_at))
        await self._commit(w, signer_private_key_hex, main_private_key_hex, validation)

    async def replace_identity(
        self,
        account_id: str,
        user: str,
        signer_private_key_hex: str,
        role: str,
        label: str,
        validation: AgentValidation | Mapping[str, Any],
        main_private_key_hex: str | None = None,
        *,
        owner_telegram_user_id: int | None = None,
        owner_chat_id: int | None = None,
        policy: RiskPolicy | None = None,
    ) -> None:
        """Atomically replace an existing account's credentials and pause new entries."""
        uid, cid = owner_telegram_user_id, owner_chat_id
        w = store.IdentityWrite(account_id, user, role, label, "replace", uid, cid, policy)
        await self._commit(w, signer_private_key_hex, main_private_key_hex, validation)

    async def remove_identity(self, account_id: str) -> bool:
        """Disable an account and purge secrets/validations while retaining Telegram history."""
        async with self._db.transaction() as conn:
            q = "SELECT id FROM accounts WHERE id=?"
            if await _conn_fetchone(conn, q, (account_id,)) is None:
                return False
            for sql in _DISCONNECT_SQLS:
                await _conn_execute(conn, sql, (account_id,))
            await _conn_execute(conn, _FAIL_OUTBOX, (now_utc_iso(), account_id))
        self.remove_cache(account_id)
        return True

    async def _commit(
        self,
        w: store.IdentityWrite,
        sk: str,
        mk: str | None,
        validation: AgentValidation | Mapping[str, Any] | None,
    ) -> None:
        _validate_write(w, validation)
        saddr = Account.from_key(sk).address
        v = validation
        val = AgentValidation.from_mapping(v) if isinstance(v, Mapping) else v
        if val is not None and val.signer_address.casefold() != saddr.casefold():
            raise ValueError("Agent validation signer does not match credential signer")
        payload = json.dumps({"signer_key": sk, "main_key": mk}).encode()
        blob = crypto.encrypt(self._key, payload, aad=credentials_aad(w.account_id))
        now = now_utc_iso()
        async with self._db.transaction() as conn:
            cur = await store.validate_commit_ownership(conn, w)
            await store.upsert_account_and_blob(conn, w, blob, ALGO_V2, now, _conn_execute)
            await store.upsert_policy_and_owner(conn, w, cur, now, _conn_execute)
            if val is not None:
                await store.upsert_agent_validation(conn, w.account_id, val, _conn_execute)
        self.replace_cache(w.account_id, w.user, sk, w.role, mk, signer_address=saddr)
        log.info("credentials imported account_id=%s role=%s", w.account_id, w.role)

    def install_cache(
        self,
        account_id: str,
        user_address: str,
        signer_private_key_hex: str,
        role: str,
        main_private_key_hex: str | None = None,
        *,
        signer_address: str | None = None,
    ) -> None:
        sk, mk = signer_private_key_hex, main_private_key_hex
        resolved = signer_address or Account.from_key(sk).address
        self._cache[account_id] = _AccountCreds(user_address, resolved, sk, mk)
        self._roles[account_id] = role

    replace_cache = install_cache

    def remove_cache(self, account_id: str) -> bool:
        existed = account_id in self._cache or account_id in self._roles
        self._cache.pop(account_id, None)
        self._roles.pop(account_id, None)
        return existed

    def private_key(self, account_id: str) -> str:
        return self._get(account_id).signer_key

    def main_private_key(self, account_id: str) -> str | None:
        return self._get(account_id).main_key

    def identity(self, account_id: str) -> TradingIdentity:
        c = self._get(account_id)
        return TradingIdentity(account_id, c.user_address, c.signer_address, self._trading_chain_id)

    def has_main_key(self, account_id: str) -> bool:
        return self._get(account_id).main_key is not None

    def account_ids(self, role: str | None = None) -> list[str]:
        if role is None:
            return list(self._cache)
        return [a for a, r in self._roles.items() if r == role]

    def _get(self, account_id: str) -> _AccountCreds:
        try:
            return self._cache[account_id]
        except KeyError:
            raise KeyError(f"unknown or not-loaded account {account_id!r}") from None
