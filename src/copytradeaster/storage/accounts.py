"""Account, encrypted credential, and copy-settings/runtime-flag repositories."""

from __future__ import annotations

import time
from collections.abc import Mapping, Sequence
from decimal import Decimal
from typing import Any

from aiosqlite import Row

from copytradeaster.domain.models import RiskPolicy
from copytradeaster.storage import sql_helpers as _sh

_CLEAR_BUILDER = (
    "builder_address=NULL, builder_name=NULL, builder_max_fee_rate=NULL,"
    " builder_agent_expires_at_ms=NULL, builder_verified_at=NULL"
)
_POLICY_COLS = (
    "risk_percent",
    "max_leverage",
    "max_entry_deviation_pct",
    "enabled",
    "allow_new_entries",
)
_POL_UPSERT_COLS = (
    "account_id risk_percent max_leverage max_entry_deviation_pct"
    " risk_base enabled allow_new_entries"
)
_DEGRADED_CLEAR = {"degraded_active": "false", "degraded_reason": "", "degraded_since": ""}
_UPSERT_ACCOUNT = _sh.upsert_sql("accounts", "id role label user_address execution_mode", "id")
_UPSERT_CRED = _sh.upsert_sql("credentials", "account_id encrypted updated_at", "account_id")
_UPSERT_FLAG = _sh.upsert_sql("app_state", "key value", "key")
_UPSERT_POLICY = _sh.upsert_sql("copy_settings", _POL_UPSERT_COLS, "account_id")


async def _upsert_flags(conn: Any, flags: Mapping[str, str]) -> None:
    for k, v in flags.items():
        await _sh.conn_run(conn, _UPSERT_FLAG, (k, v))


def _policy_params(aid: str, p: RiskPolicy, base: str) -> tuple[Any, ...]:
    vals = (aid, str(p.risk_percent), p.max_leverage, str(p.max_entry_deviation_pct))
    return (*vals, base, int(p.enabled), int(p.allow_new_entries))


class AccountRepo(_sh.Repo):
    async def upsert(
        self, id_: str, role: str, label: str, user_address: str, execution_mode: str = "REAL"
    ) -> None:
        ok = execution_mode in {"REAL", "SHADOW"}
        _sh.ensure(ok, f"unsupported execution mode: {execution_mode!r}")
        await self._exec(_UPSERT_ACCOUNT, (id_, role, label, user_address, execution_mode))

    async def get_all(self, role: str | None = None) -> list[Row]:
        where, params = (" WHERE role=?", (role,)) if role is not None else ("", ())
        return await self._all(f"SELECT * FROM accounts{where} ORDER BY id", params)

    async def get(self, id_: str) -> Row | None:
        return await self._one("SELECT * FROM accounts WHERE id=?", (id_,))

    async def enabled_real(self) -> list[Row]:
        sql = (
            "SELECT * FROM accounts WHERE COALESCE(execution_mode, 'REAL')='REAL'"
            " AND enabled=1 ORDER BY id"
        )
        return await self._all(sql)

    async def get_builder_snapshot(self, id_: str) -> Row | None:
        sql = (
            "SELECT identity_source, builder_address, builder_name, builder_max_fee_rate,"
            " builder_agent_expires_at_ms, builder_verified_at FROM accounts WHERE id=?"
        )
        return await self._one(sql, (id_,))

    async def set_builder_snapshot(
        self,
        id_: str,
        *,
        builder_address: str,
        builder_name: str,
        builder_max_fee_rate: str,
        builder_agent_expires_at_ms: int,
        builder_verified_at: str,
    ) -> None:
        sql = (
            "UPDATE accounts SET identity_source='builder', builder_address=?, builder_name=?,"
            " builder_max_fee_rate=?, builder_agent_expires_at_ms=?, builder_verified_at=?"
            " WHERE id=?"
        )
        head = (builder_address, builder_name, builder_max_fee_rate)
        await self._exec(sql, (*head, int(builder_agent_expires_at_ms), builder_verified_at, id_))

    async def set_identity_direct(self, id_: str) -> None:
        sql = (
            f"UPDATE accounts SET identity_source='direct', {_CLEAR_BUILDER},"
            " builder_fee_policy=NULL WHERE id=?"
        )
        await self._exec(sql, (id_,))

    async def set_builder_fee_policy(self, id_: str, policy: str) -> None:
        _sh.ensure(isinstance(policy, str) and policy.strip(), "builder fee policy is required")
        await self._exec(
            "UPDATE accounts SET builder_fee_policy=? WHERE id=?", (policy.strip(), id_)
        )

    async def clear_builder_snapshot(self, id_: str) -> None:
        await self._exec(f"UPDATE accounts SET {_CLEAR_BUILDER} WHERE id=?", (id_,))


class CredentialRepo(_sh.Repo):
    async def put_encrypted(self, account_id: str, blob: bytes) -> None:
        await self._exec(_UPSERT_CRED, (account_id, blob, _sh.now_iso()))

    async def get(self, account_id: str) -> bytes:
        blob = await self.get_optional(account_id)
        if blob is None:
            raise KeyError(f"no credentials for account {account_id!r}")
        return blob

    async def get_optional(self, account_id: str) -> bytes | None:
        r = await self._one("SELECT encrypted FROM credentials WHERE account_id=?", (account_id,))
        return None if r is None else bytes(r["encrypted"])

    async def delete(self, account_id: str) -> bool:
        rc, _ = await self._exec("DELETE FROM credentials WHERE account_id=?", (account_id,))
        return rc > 0


class SettingsRepo(_sh.Repo):
    @staticmethod
    def _build_policy(r: Row, **ov: Any) -> RiskPolicy:
        v = [r[k] if ov.get(k) is None else ov[k] for k in _POLICY_COLS]
        return RiskPolicy(v[0], int(v[1]), v[2], bool(v[3]), bool(v[4]))

    async def get_policy(self, account_id: str) -> RiskPolicy | None:
        r = await self._one("SELECT * FROM copy_settings WHERE account_id=?", (account_id,))
        return None if r is None else self._build_policy(r)

    async def upsert_policy(
        self, policy: RiskPolicy, account_id: str, risk_base: str = "available_balance"
    ) -> None:
        await self._exec(_UPSERT_POLICY, _policy_params(account_id, policy, risk_base))

    async def patch_policy(
        self,
        account_id: str,
        *,
        risk_percent: Decimal | str | int | None = None,
        max_leverage: int | None = None,
        max_entry_deviation_pct: Decimal | str | int | None = None,
        enabled: bool | None = None,
        allow_new_entries: bool | None = None,
        risk_base: str | None = None,
    ) -> RiskPolicy | None:
        ov = {k: v for k, v in locals().items() if k in _POLICY_COLS}
        async with self.db.transaction() as conn:
            sql = "SELECT * FROM copy_settings WHERE account_id=?"
            r = await _sh.conn_one(conn, sql, (account_id,))
            if r is None:
                return None
            policy = self._build_policy(r, **ov)
            base = r["risk_base"] if risk_base is None else str(risk_base)
            await _sh.conn_run(conn, _UPSERT_POLICY, _policy_params(account_id, policy, base))
            return policy

    async def patch(self, account_id: str, **changes: Any) -> RiskPolicy | None:
        return await self.patch_policy(account_id, **changes)

    async def set_allow_new_entries(self, account_id: str, allowed: bool) -> RiskPolicy | None:
        return await self.patch_policy(account_id, allow_new_entries=allowed)

    async def set_enabled(self, account_id: str, enabled: bool) -> RiskPolicy | None:
        return await self.patch_policy(account_id, enabled=enabled)

    async def get_flag(self, key: str) -> str | None:
        row = await self._one("SELECT value FROM app_state WHERE key=?", (key,))
        return None if row is None else str(row["value"])

    async def get_flags(self, keys: Sequence[str]) -> dict[str, str | None]:
        uniq = tuple(dict.fromkeys(str(k) for k in keys))
        if not uniq:
            return {}
        sql = f"SELECT key, value FROM app_state WHERE key IN ({_sh.marks(len(uniq))})"
        rows = await self._all(sql, uniq)
        return {**dict.fromkeys(uniq, None), **{str(r["key"]): str(r["value"]) for r in rows}}

    async def set_flags(self, flags: Mapping[str, str]) -> None:
        if flags:
            async with self.db.transaction() as conn:
                await _upsert_flags(conn, flags)

    async def set_flag(self, key: str, value: str) -> None:
        if key != "degraded":
            await self._exec(_UPSERT_FLAG, (key, value))
            return
        sel = "SELECT value FROM app_state WHERE key='degraded_active'"
        async with self.db.transaction() as conn:
            prev = await _sh.conn_one(conn, sel)
            updates = {"degraded": value, "degraded_active": "true", "degraded_reason": value}
            if prev is None or str(prev["value"]) != "true":
                updates["degraded_since"] = str(int(time.time() * 1000))
            await _upsert_flags(conn, updates)

    async def start_runtime(self, runtime_id: str, now_ms: int) -> None:
        now = str(now_ms)
        rt = {"ready": "false", "runtime_id": runtime_id, "started_at": now, "heartbeat_at": now}
        await self.set_flags({**rt, **_DEGRADED_CLEAR})

    async def heartbeat(self, runtime_id: str, now_ms: int) -> bool:
        async with self.db.transaction() as conn:
            row = await _sh.conn_one(conn, "SELECT value FROM app_state WHERE key='runtime_id'")
            if row is None or str(row["value"]) != runtime_id:
                return False
            await _upsert_flags(conn, {"heartbeat_at": str(now_ms)})
            return True

    async def clear_degraded(self) -> None:
        await self.set_flags(_DEGRADED_CLEAR)
