"""Agent validation snapshots and encrypted Builder onboarding attempt storage."""

from __future__ import annotations

import inspect
import json
from collections.abc import Mapping
from dataclasses import dataclass, field
from typing import Any

from aiosqlite import Row

from copytradeaster.credentials import crypto
from copytradeaster.storage.database import Database
from copytradeaster.storage.sql_helpers import _as_iso, _now_iso

_ALGO_V1 = "AESGCM-v1"
_ALGO_V2 = "AESGCM-v2"
_SUPPORTED_ALGOS: frozenset[str] = frozenset({_ALGO_V1, _ALGO_V2})


def _attempt_aad(telegram_user_id: int, pending_id: str) -> bytes:
    """Canonical AES-GCM associated data binding one attempt to its owner/id."""
    return f"copytradeaster:builder_attempt:v2:{int(telegram_user_id)}:{pending_id}".encode()


def _crypto_supports_aad() -> bool:
    """Detect whether the active crypto module accepts the ``aad`` keyword (Seam A)."""
    try:
        return "aad" in inspect.signature(crypto.encrypt).parameters
    except (TypeError, ValueError):
        return False


@dataclass(frozen=True, slots=True)
class AgentValidation:
    """Safe, persisted snapshot of the last signed Agent permission check."""

    signer_address: str
    can_read: bool
    can_perp_trade: bool
    can_withdraw: bool
    expired_ms: int
    ip_whitelist: str
    status: str
    checked_at: str
    last_error_code: str | None = None

    def __post_init__(self) -> None:
        object.__setattr__(self, "checked_at", _as_iso(self.checked_at))
        object.__setattr__(self, "expired_ms", int(self.expired_ms))
        object.__setattr__(self, "can_read", bool(self.can_read))
        object.__setattr__(self, "can_perp_trade", bool(self.can_perp_trade))
        object.__setattr__(self, "can_withdraw", bool(self.can_withdraw))

    @classmethod
    def from_mapping(cls, value: Mapping[str, Any]) -> AgentValidation:
        whitelist = value.get("ip_whitelist", "")
        if not isinstance(whitelist, str):
            whitelist = json.dumps(whitelist, separators=(",", ":"), sort_keys=True)
        return cls(
            signer_address=str(value["signer_address"]),
            can_read=bool(value["can_read"]),
            can_perp_trade=bool(value["can_perp_trade"]),
            can_withdraw=bool(value["can_withdraw"]),
            expired_ms=int(value["expired_ms"]),
            ip_whitelist=whitelist,
            status=str(value["status"]),
            checked_at=_as_iso(value.get("checked_at")),
            last_error_code=(
                None if value.get("last_error_code") is None else str(value["last_error_code"])
            ),
        )


class AgentValidationRepo:
    """Repository for the latest safe Agent permission snapshot."""

    def __init__(self, db: Database) -> None:
        self.db = db

    async def upsert(
        self,
        account_id: str,
        validation: AgentValidation | Mapping[str, Any] | None = None,
        **fields: Any,
    ) -> None:
        if validation is None:
            validation = fields
        elif fields:
            raise TypeError("pass validation either as a record or as keyword fields")
        record = (
            validation
            if isinstance(validation, AgentValidation)
            else AgentValidation.from_mapping(validation)
        )
        await self.db.execute_write(
            "INSERT INTO agent_validations(account_id, signer_address, can_read, "
            "can_perp_trade, can_withdraw, expired_ms, ip_whitelist, status, checked_at, "
            "last_error_code) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?) "
            "ON CONFLICT(account_id) DO UPDATE SET signer_address=excluded.signer_address, "
            "can_read=excluded.can_read, can_perp_trade=excluded.can_perp_trade, "
            "can_withdraw=excluded.can_withdraw, expired_ms=excluded.expired_ms, "
            "ip_whitelist=excluded.ip_whitelist, status=excluded.status, "
            "checked_at=excluded.checked_at, last_error_code=excluded.last_error_code",
            (
                account_id,
                record.signer_address,
                int(record.can_read),
                int(record.can_perp_trade),
                int(record.can_withdraw),
                record.expired_ms,
                record.ip_whitelist,
                record.status,
                record.checked_at,
                record.last_error_code,
            ),
        )

    async def get(self, account_id: str) -> Row | None:
        return await self.db.fetchone(
            "SELECT * FROM agent_validations WHERE account_id=?", (account_id,)
        )

    async def delete(self, account_id: str) -> bool:
        rowcount, _ = await self.db.execute_write(
            "DELETE FROM agent_validations WHERE account_id=?", (account_id,)
        )
        return rowcount == 1


@dataclass(slots=True)
class BuilderOnboardingAttempt:
    pending_id: str
    telegram_user_id: int
    account_id: str
    user_address: str
    signer_address: str
    signer_private_key: str = field(repr=False)
    params: dict = field(default_factory=dict)
    state: str = "PREPARED"
    approval_deadline_ms: int = 0
    agent_expires_at_ms: int = 0
    created_at: str = ""
    updated_at: str = ""
    last_error_code: str | None = None


class BuilderOnboardingAttemptsRepo:
    """Encrypted persistent storage for in-flight Builder onboarding attempts."""

    def __init__(self, db: Database, encryption_key: bytes) -> None:
        self.db = db
        self._key = encryption_key

    async def save(self, attempt: BuilderOnboardingAttempt) -> None:
        payload = json.dumps(
            {
                "signer_private_key": attempt.signer_private_key,
                "params": attempt.params,
            },
            ensure_ascii=False,
        ).encode("utf-8")
        if _crypto_supports_aad():
            aad = _attempt_aad(attempt.telegram_user_id, attempt.pending_id)
            encrypted = crypto.encrypt(self._key, payload, aad=aad)  # type: ignore[call-arg]
            algo = _ALGO_V2
        else:
            encrypted = crypto.encrypt(self._key, payload)
            algo = _ALGO_V1
        now = _now_iso()
        created_at = _as_iso(attempt.created_at) if attempt.created_at else now
        updated_at = now
        await self.db.execute_write(
            """
            INSERT INTO builder_onboarding_attempts(
              pending_id, telegram_user_id, account_id, user_address, signer_address,
              encrypted_payload, algo, state, approval_deadline_ms, agent_expires_at_ms,
              created_at, updated_at, last_error_code
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(telegram_user_id) DO UPDATE SET
              pending_id=excluded.pending_id,
              account_id=excluded.account_id,
              user_address=excluded.user_address,
              signer_address=excluded.signer_address,
              encrypted_payload=excluded.encrypted_payload,
              algo=excluded.algo,
              state=excluded.state,
              approval_deadline_ms=excluded.approval_deadline_ms,
              agent_expires_at_ms=excluded.agent_expires_at_ms,
              updated_at=excluded.updated_at,
              last_error_code=excluded.last_error_code
            """,
            (
                attempt.pending_id,
                int(attempt.telegram_user_id),
                attempt.account_id,
                attempt.user_address,
                attempt.signer_address,
                encrypted,
                algo,
                attempt.state,
                int(attempt.approval_deadline_ms),
                int(attempt.agent_expires_at_ms),
                created_at,
                updated_at,
                attempt.last_error_code,
            ),
        )

    def _row_to_attempt(self, row: Any) -> BuilderOnboardingAttempt:
        algo = str(row["algo"] or "")
        if algo not in _SUPPORTED_ALGOS:
            raise ValueError(f"unsupported onboarding attempt encryption algorithm: {algo!r}")
        blob = bytes(row["encrypted_payload"])
        if algo == _ALGO_V2:
            if not _crypto_supports_aad():
                raise ValueError("AESGCM-v2 decryption requires AAD-capable crypto")
            aad = _attempt_aad(int(row["telegram_user_id"]), str(row["pending_id"]))
            decrypted_bytes = crypto.decrypt(self._key, blob, aad=aad)  # type: ignore[call-arg]
        else:
            decrypted_bytes = crypto.decrypt(self._key, blob)
        payload = json.loads(decrypted_bytes.decode("utf-8"))
        return BuilderOnboardingAttempt(
            pending_id=str(row["pending_id"]),
            telegram_user_id=int(row["telegram_user_id"]),
            account_id=str(row["account_id"]),
            user_address=str(row["user_address"]),
            signer_address=str(row["signer_address"]),
            signer_private_key=str(payload["signer_private_key"]),
            params=dict(payload["params"]),
            state=str(row["state"]),
            approval_deadline_ms=int(row["approval_deadline_ms"]),
            agent_expires_at_ms=int(row["agent_expires_at_ms"]),
            created_at=str(row["created_at"]),
            updated_at=str(row["updated_at"]),
            last_error_code=(
                str(row["last_error_code"]) if row["last_error_code"] is not None else None
            ),
        )

    async def get_by_user_id(self, telegram_user_id: int) -> BuilderOnboardingAttempt | None:
        row = await self.db.fetchone(
            "SELECT * FROM builder_onboarding_attempts WHERE telegram_user_id=?",
            (int(telegram_user_id),),
        )
        if row is None:
            return None
        return self._row_to_attempt(row)

    async def get_by_pending_id(self, pending_id: str) -> BuilderOnboardingAttempt | None:
        row = await self.db.fetchone(
            "SELECT * FROM builder_onboarding_attempts WHERE pending_id=?",
            (str(pending_id),),
        )
        if row is None:
            return None
        return self._row_to_attempt(row)

    async def update_state(
        self,
        pending_id: str,
        state: str,
        *,
        last_error_code: str | None = None,
    ) -> bool:
        now = _now_iso()
        query = (
            "UPDATE builder_onboarding_attempts "
            "SET state=?, updated_at=?, last_error_code=? WHERE pending_id=?"
        )
        rowcount, _ = await self.db.execute_write(
            query,
            (state, now, last_error_code, str(pending_id)),
        )
        return rowcount > 0

    async def delete(self, telegram_user_id: int) -> bool:
        rowcount, _ = await self.db.execute_write(
            "DELETE FROM builder_onboarding_attempts WHERE telegram_user_id=?",
            (int(telegram_user_id),),
        )
        return rowcount > 0

    async def delete_by_pending_id(self, pending_id: str) -> bool:
        rowcount, _ = await self.db.execute_write(
            "DELETE FROM builder_onboarding_attempts WHERE pending_id=?",
            (str(pending_id),),
        )
        return rowcount > 0

    async def cleanup_expired_prepared(self, now_ms: int) -> int:
        query = (
            "DELETE FROM builder_onboarding_attempts "
            "WHERE state='PREPARED' AND approval_deadline_ms < ?"
        )
        rowcount, _ = await self.db.execute_write(query, (int(now_ms),))
        return rowcount


__all__ = [
    "AgentValidation",
    "AgentValidationRepo",
    "BuilderOnboardingAttempt",
    "BuilderOnboardingAttemptsRepo",
]
