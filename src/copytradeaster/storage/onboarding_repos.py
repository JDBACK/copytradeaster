"""Agent validation snapshots and encrypted Builder onboarding attempt storage."""

from __future__ import annotations

import json
from collections.abc import Mapping
from dataclasses import astuple, dataclass, field
from typing import Any

from aiosqlite import Row

from copytradeaster.credentials import crypto
from copytradeaster.storage import sql_helpers as _sh
from copytradeaster.storage.database import Database

_ALGO_V1, _ALGO_V2 = "AESGCM-v1", "AESGCM-v2"
_SUPPORTED_ALGOS: frozenset[str] = frozenset({_ALGO_V1, _ALGO_V2})
_ATTEMPT_COLS: frozenset[str] = frozenset({"telegram_user_id", "pending_id"})
_VAL_COLS = (
    "account_id signer_address can_read can_perp_trade can_withdraw expired_ms"
    " ip_whitelist status checked_at last_error_code"
)
_UPSERT_VALIDATION = _sh.upsert_sql("agent_validations", _VAL_COLS, "account_id")
_ATT_UPD = (
    "pending_id account_id user_address signer_address encrypted_payload algo state"
    " approval_deadline_ms agent_expires_at_ms updated_at last_error_code"
)
_UPSERT_ATTEMPT = _sh.upsert_sql(
    "builder_onboarding_attempts",
    f"telegram_user_id created_at {_ATT_UPD}",
    "telegram_user_id",
    _ATT_UPD,
)


def _attempt_aad(uid: int, pid: str) -> bytes:
    return f"copytradeaster:builder_attempt:v2:{int(uid)}:{pid}".encode()


@dataclass(frozen=True, slots=True)
class AgentValidation:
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
        object.__setattr__(self, "checked_at", _sh.as_iso(self.checked_at))
        object.__setattr__(self, "expired_ms", int(self.expired_ms))
        for attr in ("can_read", "can_perp_trade", "can_withdraw"):
            object.__setattr__(self, attr, bool(getattr(self, attr)))

    @classmethod
    def from_mapping(cls, v: Mapping[str, Any]) -> AgentValidation:
        wl = v.get("ip_whitelist", "")
        if not isinstance(wl, str):
            wl = json.dumps(wl, separators=(",", ":"), sort_keys=True)
        flags = (bool(v["can_read"]), bool(v["can_perp_trade"]), bool(v["can_withdraw"]))
        err = v.get("last_error_code")
        tail = (
            wl,
            str(v["status"]),
            _sh.as_iso(v.get("checked_at")),
            None if err is None else str(err),
        )
        return cls(str(v["signer_address"]), *flags, int(v["expired_ms"]), *tail)


class AgentValidationRepo(_sh.Repo):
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
        is_rec = isinstance(validation, AgentValidation)
        rec = validation if is_rec else AgentValidation.from_mapping(validation)
        vals = tuple(int(v) if isinstance(v, bool) else v for v in astuple(rec))
        await self._exec(_UPSERT_VALIDATION, (account_id, *vals))

    async def get(self, account_id: str) -> Row | None:
        return await self._one("SELECT * FROM agent_validations WHERE account_id=?", (account_id,))

    async def delete(self, account_id: str) -> bool:
        rc, _ = await self._exec("DELETE FROM agent_validations WHERE account_id=?", (account_id,))
        return rc == 1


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


class BuilderOnboardingAttemptsRepo(_sh.Repo):
    def __init__(self, db: Database, encryption_key: bytes) -> None:
        super().__init__(db)
        self._key = encryption_key

    async def save(self, a: BuilderOnboardingAttempt) -> None:
        body = {"signer_private_key": a.signer_private_key, "params": a.params}
        raw = json.dumps(body, ensure_ascii=False).encode("utf-8")
        enc = crypto.encrypt(self._key, raw, aad=_attempt_aad(a.telegram_user_id, a.pending_id))
        now = _sh.now_iso()
        created = _sh.as_iso(a.created_at) if a.created_at else now
        ident = (int(a.telegram_user_id), created, a.pending_id, a.account_id, a.user_address)
        meta = (a.signer_address, enc, _ALGO_V2, a.state, int(a.approval_deadline_ms))
        tail = (int(a.agent_expires_at_ms), now, a.last_error_code)
        await self._exec(_UPSERT_ATTEMPT, (*ident, *meta, *tail))

    def _row_to_attempt(self, r: Any) -> BuilderOnboardingAttempt:
        algo = str(r["algo"] or "")
        msg = f"unsupported onboarding attempt encryption algorithm: {algo!r}"
        _sh.ensure(algo in _SUPPORTED_ALGOS, msg)
        uid, pid = int(r["telegram_user_id"]), str(r["pending_id"])
        aad = _attempt_aad(uid, pid) if algo == _ALGO_V2 else None
        p = json.loads(
            crypto.decrypt(self._key, bytes(r["encrypted_payload"]), aad=aad).decode("utf-8")
        )
        ident = (pid, uid, str(r["account_id"]), str(r["user_address"]), str(r["signer_address"]))
        times = (int(r["approval_deadline_ms"]), int(r["agent_expires_at_ms"]))
        err = r["last_error_code"]
        tail = (str(r["created_at"]), str(r["updated_at"]), None if err is None else str(err))
        key_p = (str(p["signer_private_key"]), dict(p["params"]), str(r["state"]))
        return BuilderOnboardingAttempt(*ident, *key_p, *times, *tail)

    async def _get_by(self, col: str, value: Any) -> BuilderOnboardingAttempt | None:
        _sh.ensure(col in _ATTEMPT_COLS, f"unsupported attempt lookup column: {col!r}")
        row = await self._one(f"SELECT * FROM builder_onboarding_attempts WHERE {col}=?", (value,))
        return None if row is None else self._row_to_attempt(row)

    async def get_by_user_id(self, telegram_user_id: int) -> BuilderOnboardingAttempt | None:
        return await self._get_by("telegram_user_id", int(telegram_user_id))

    async def get_by_pending_id(self, pending_id: str) -> BuilderOnboardingAttempt | None:
        return await self._get_by("pending_id", str(pending_id))

    async def update_state(
        self, pending_id: str, state: str, *, last_error_code: str | None = None
    ) -> bool:
        sql = (
            "UPDATE builder_onboarding_attempts SET state=?, updated_at=?, last_error_code=?"
            " WHERE pending_id=?"
        )
        rc, _ = await self._exec(sql, (state, _sh.now_iso(), last_error_code, str(pending_id)))
        return rc > 0

    async def _delete_by(self, col: str, value: Any) -> bool:
        _sh.ensure(col in _ATTEMPT_COLS, f"unsupported attempt delete column: {col!r}")
        rc, _ = await self._exec(f"DELETE FROM builder_onboarding_attempts WHERE {col}=?", (value,))
        return rc > 0

    async def delete(self, telegram_user_id: int) -> bool:
        return await self._delete_by("telegram_user_id", int(telegram_user_id))

    async def delete_by_pending_id(self, pending_id: str) -> bool:
        return await self._delete_by("pending_id", str(pending_id))

    async def cleanup_expired_prepared(self, now_ms: int) -> int:
        sql = (
            "DELETE FROM builder_onboarding_attempts"
            " WHERE state='PREPARED' AND approval_deadline_ms < ?"
        )
        rc, _ = await self._exec(sql, (int(now_ms),))
        return rc
