"""Atomic SQLite transaction helpers for credential, account, policy, and validation writes."""

from __future__ import annotations

from dataclasses import astuple, dataclass
from decimal import Decimal
from typing import Any, NamedTuple

from copytradeaster.domain.models import RiskPolicy
from copytradeaster.storage import repositories as repo

_DEFAULT_POLICY = RiskPolicy(Decimal("0.01"), 20, Decimal("0.01"))
_EXEC = repo._conn_execute


def _upsert_sql(table: str, key: str, cols_spec: str) -> str:
    cols = cols_spec.split()
    all_cols = (key, *cols)
    ph, sets = ", ".join("?" * len(all_cols)), ", ".join(f"{c}=excluded.{c}" for c in cols)
    return (
        f"INSERT INTO {table}({', '.join(all_cols)}) VALUES ({ph}) "
        f"ON CONFLICT({key}) DO UPDATE SET {sets}"
    )


_UPSERT_ACCOUNT = _upsert_sql(
    "accounts",
    "id",
    "role label user_address enabled execution_mode identity_source builder_address "
    "builder_name builder_max_fee_rate builder_agent_expires_at_ms builder_verified_at",
)
_UPSERT_CREDENTIAL = _upsert_sql("credentials", "account_id", "encrypted algo updated_at")
_UPSERT_VALIDATION = _upsert_sql(
    "agent_validations",
    "account_id",
    "signer_address can_read can_perp_trade can_withdraw expired_ms "
    "ip_whitelist status checked_at last_error_code",
)
_UPSERT_OWNER = (
    "INSERT INTO telegram_users(telegram_user_id, chat_id, account_id, role, "
    "notifications_enabled, created_at, updated_at) VALUES (?, ?, ?, 'USER', 1, ?, ?) "
    "ON CONFLICT(telegram_user_id) DO UPDATE SET chat_id=excluded.chat_id, "
    "account_id=excluded.account_id, updated_at=excluded.updated_at"
)
_INSERT_POLICY = (
    "INSERT INTO copy_settings(account_id, risk_percent, max_leverage, "
    "max_entry_deviation_pct, risk_base, enabled, allow_new_entries) VALUES (?, ?, ?, ?, ?, ?, ?)"
)
_PAUSE_POLICY = (
    "UPDATE copy_settings SET enabled=CASE WHEN ? THEN 1 ELSE enabled END, "
    "allow_new_entries=0 WHERE account_id=?"
)


class CommitMode(NamedTuple):
    paused: bool
    require_validation: bool
    require_existing: bool
    reject_enabled: bool
    allow_disabled_addr_change: bool


COMMIT_MODES = {
    "cli": CommitMode(False, False, False, False, False),
    "onboard": CommitMode(True, True, False, True, True),
    "replace": CommitMode(True, True, True, False, False),
}


@dataclass(frozen=True, slots=True)
class IdentityWrite:
    account_id: str
    user: str
    role: str
    label: str
    mode: str
    owner_uid: int | None = None
    owner_chat_id: int | None = None
    policy: RiskPolicy | None = None
    identity_source: str = "direct"
    builder: tuple[Any, ...] = (None, None, None, None, None)


async def validate_commit_ownership(conn: Any, w: IdentityWrite) -> Any | None:
    """Check existing account state and Telegram owner exclusivity inside a transaction."""
    mode = COMMIT_MODES[w.mode]

    async def q(sql: str, arg: Any) -> Any:
        return await repo._conn_fetchone(conn, sql, (arg,))

    cur = await q("SELECT id, role, user_address, enabled FROM accounts WHERE id=?", w.account_id)
    if mode.require_existing and cur is None:
        raise KeyError(f"unknown account {w.account_id!r}")
    if cur is not None:
        if str(cur["role"]) != w.role:
            raise ValueError("account role cannot change during credential replacement")
        if mode.reject_enabled and int(cur["enabled"]):
            msg = f"enabled account {w.account_id!r} already exists; use replace_identity"
            raise repo.OwnershipConflictError(msg)
        same = str(cur["user_address"]).casefold() == w.user.casefold()
        if (not mode.allow_disabled_addr_change or int(cur["enabled"])) and not same:
            raise ValueError("replacement user address must match the existing account")
    uid = w.owner_uid
    cur_own = await q(
        "SELECT telegram_user_id FROM telegram_users WHERE account_id=?", w.account_id
    )
    if cur_own and uid is not None and int(cur_own["telegram_user_id"]) != int(uid):
        msg = f"account {w.account_id!r} already has another Telegram owner"
        raise repo.OwnershipConflictError(msg)
    if uid is not None:
        sql_u = "SELECT role, account_id FROM telegram_users WHERE telegram_user_id=?"
        if (owner := await q(sql_u, int(uid))) is not None:
            if owner["role"] not in {"USER", "ADMIN"}:
                raise repo.OwnershipConflictError("unsupported Telegram owner role")
            if owner["account_id"] not in (None, w.account_id):
                old = await q("SELECT enabled FROM accounts WHERE id=?", owner["account_id"])
                if old is None or int(old["enabled"]):
                    msg = f"Telegram user {uid} already owns another account"
                    raise repo.OwnershipConflictError(msg)
    return cur


async def upsert_account_and_blob(
    conn: Any, w: IdentityWrite, blob: bytes, algo: str, now: str, execute: Any = _EXEC
) -> None:
    """Upsert the REAL account row and its encrypted credential blob."""
    acct = (w.account_id, w.role, w.label, w.user, 1, "REAL", w.identity_source, *w.builder)
    await execute(conn, _UPSERT_ACCOUNT, acct)
    await execute(conn, _UPSERT_CREDENTIAL, (w.account_id, blob, algo, now))


async def upsert_policy_and_owner(
    conn: Any, w: IdentityWrite, cur: Any | None, now: str, execute: Any = _EXEC
) -> None:
    """Initialize or pause copy_settings and bind the Telegram owner row."""
    mode = COMMIT_MODES[w.mode]
    q_pol = "SELECT 1 FROM copy_settings WHERE account_id=?"
    if await repo._conn_fetchone(conn, q_pol, (w.account_id,)) is None:
        p = w.policy or _DEFAULT_POLICY
        allow_new = 0 if mode.paused else int(p.allow_new_entries)
        row = (w.account_id, str(p.risk_percent), p.max_leverage, str(p.max_entry_deviation_pct))
        await execute(conn, _INSERT_POLICY, (*row, "available_balance", int(p.enabled), allow_new))
    elif mode.paused:
        reactivate = int(
            cur is not None and not int(cur["enabled"]) and mode.allow_disabled_addr_change
        )
        await execute(conn, _PAUSE_POLICY, (reactivate, w.account_id))
    if w.owner_uid is not None:
        u = (int(w.owner_uid), int(w.owner_chat_id), w.account_id, now, now)
        await execute(conn, _UPSERT_OWNER, u)


async def upsert_agent_validation(
    conn: Any, account_id: str, v: repo.AgentValidation, execute: Any = _EXEC
) -> None:
    """Upsert an account's Agent permission validation snapshot."""
    row = (account_id, *(int(x) if isinstance(x, bool) else x for x in astuple(v)))
    await execute(conn, _UPSERT_VALIDATION, row)
