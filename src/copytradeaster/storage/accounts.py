"""Account, encrypted credential, and copy-settings/runtime-flag repositories."""

from __future__ import annotations

import time
from decimal import Decimal
from typing import Any

from aiosqlite import Row

from copytradeaster.domain.models import RiskPolicy
from copytradeaster.storage.database import Database
from copytradeaster.storage.sql_helpers import _conn_execute, _conn_fetchone, _now_iso


class AccountRepo:
    def __init__(self, db: Database) -> None:
        self.db = db

    async def upsert(
        self,
        id_: str,
        role: str,
        label: str,
        user_address: str,
        execution_mode: str = "REAL",
    ) -> None:
        if execution_mode not in {"REAL", "SHADOW"}:
            raise ValueError(f"unsupported execution mode: {execution_mode!r}")
        await self.db.execute_write(
            """
            INSERT INTO accounts(id, role, label, user_address, execution_mode)
            VALUES (?, ?, ?, ?, ?)
            ON CONFLICT(id) DO UPDATE SET
              role=excluded.role, label=excluded.label, user_address=excluded.user_address,
              execution_mode=excluded.execution_mode
            """,
            (id_, role, label, user_address, execution_mode),
        )

    async def get_all(self, role: str | None = None) -> list[Row]:
        if role is None:
            return await self.db.fetchall("SELECT * FROM accounts ORDER BY id")
        return await self.db.fetchall("SELECT * FROM accounts WHERE role=? ORDER BY id", (role,))

    async def get(self, id_: str) -> Row | None:
        return await self.db.fetchone("SELECT * FROM accounts WHERE id=?", (id_,))

    async def enabled_real(self) -> list[Row]:
        """Return boot/runtime accounts with live REAL credentials expected."""
        return await self.db.fetchall(
            "SELECT * FROM accounts "
            "WHERE COALESCE(execution_mode, 'REAL')='REAL' AND enabled=1 ORDER BY id"
        )

    async def get_builder_snapshot(self, id_: str) -> Row | None:
        """Return the durable Builder attestation snapshot for one account.

        The snapshot is last-known evidence, never proof: callers must not
        treat its presence as a verified Builder authorization.
        """
        return await self.db.fetchone(
            "SELECT identity_source, builder_address, builder_name, builder_max_fee_rate, "
            "builder_agent_expires_at_ms, builder_verified_at "
            "FROM accounts WHERE id=?",
            (id_,),
        )  # type: ignore[return-value]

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
        """Persist a freshly verified Builder proof for a builder account."""
        await self.db.execute_write(
            "UPDATE accounts SET identity_source='builder', builder_address=?, builder_name=?, "
            "builder_max_fee_rate=?, builder_agent_expires_at_ms=?, builder_verified_at=? "
            "WHERE id=?",
            (
                builder_address,
                builder_name,
                builder_max_fee_rate,
                int(builder_agent_expires_at_ms),
                builder_verified_at,
                id_,
            ),
        )

    async def set_identity_direct(self, id_: str) -> None:
        """Mark an account direct and atomically drop any Builder proof.

        The Builder fee policy goes with it: it describes how the exchange
        charges *this* identity, so a direct account must not inherit it.
        """
        await self.db.execute_write(
            "UPDATE accounts SET identity_source='direct', builder_address=NULL, "
            "builder_name=NULL, builder_max_fee_rate=NULL, "
            "builder_agent_expires_at_ms=NULL, builder_verified_at=NULL, "
            "builder_fee_policy=NULL "
            "WHERE id=?",
            (id_,),
        )

    async def set_builder_fee_policy(self, id_: str, policy: str) -> None:
        """Record the measured Builder fee policy (``<policy>:<environment>``).

        Written only by a signed exchange proof (never by configuration): the
        money layer reads it back through ``HistoryRepository.builder_policy``
        and unlocks the net trade result only where it was measured.
        """
        if not isinstance(policy, str) or not policy.strip():
            raise ValueError("builder fee policy is required")
        await self.db.execute_write(
            "UPDATE accounts SET builder_fee_policy=? WHERE id=?",
            (policy.strip(), id_),
        )

    async def clear_builder_snapshot(self, id_: str) -> None:
        """Invalidate a stale Builder proof without changing the source marker."""
        await self.db.execute_write(
            "UPDATE accounts SET builder_address=NULL, builder_name=NULL, "
            "builder_max_fee_rate=NULL, builder_agent_expires_at_ms=NULL, builder_verified_at=NULL "
            "WHERE id=?",
            (id_,),
        )


class CredentialRepo:
    def __init__(self, db: Database) -> None:
        self.db = db

    async def put_encrypted(self, account_id: str, blob: bytes) -> None:
        await self.db.execute_write(
            """
            INSERT INTO credentials(account_id, encrypted, updated_at) VALUES (?, ?, ?)
            ON CONFLICT(account_id) DO UPDATE SET
              encrypted=excluded.encrypted, updated_at=excluded.updated_at
            """,
            (account_id, blob, _now_iso()),
        )

    async def get(self, account_id: str) -> bytes:
        row = await self.db.fetchone(
            "SELECT encrypted FROM credentials WHERE account_id=?", (account_id,)
        )
        if row is None:
            raise KeyError(f"no credentials for account {account_id!r}")
        return bytes(row["encrypted"])

    async def get_optional(self, account_id: str) -> bytes | None:
        row = await self.db.fetchone(
            "SELECT encrypted FROM credentials WHERE account_id=?", (account_id,)
        )
        return None if row is None else bytes(row["encrypted"])

    async def delete(self, account_id: str) -> bool:
        rowcount, _ = await self.db.execute_write(
            "DELETE FROM credentials WHERE account_id=?", (account_id,)
        )
        return rowcount > 0


class SettingsRepo:
    def __init__(self, db: Database) -> None:
        self.db = db

    async def get_policy(self, account_id: str) -> RiskPolicy | None:
        cache = getattr(self.db, "_policy_cache", None)
        if cache is not None:
            hit, value = cache.get(account_id)
            if hit:
                return value
            token = cache.token(account_id)
        row = await self.db.fetchone(
            "SELECT * FROM copy_settings WHERE account_id=?", (account_id,)
        )
        policy = (
            None
            if row is None
            else RiskPolicy(
                risk_percent=Decimal(row["risk_percent"]),
                max_leverage=int(row["max_leverage"]),
                max_entry_deviation_pct=Decimal(row["max_entry_deviation_pct"]),
                enabled=bool(row["enabled"]),
                allow_new_entries=bool(row["allow_new_entries"]),
            )
        )
        if cache is not None:
            cache.put_if_fresh(account_id, policy, token)
        return policy

    async def upsert_policy(
        self, policy: RiskPolicy, account_id: str, risk_base: str = "available_balance"
    ) -> None:
        cache = getattr(self.db, "_policy_cache", None)
        await self.db.execute_write(
            """
            INSERT INTO copy_settings(account_id, risk_percent, max_leverage,
                                      max_entry_deviation_pct, risk_base, enabled,
                                      allow_new_entries)
            VALUES (?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(account_id) DO UPDATE SET
              risk_percent=excluded.risk_percent, max_leverage=excluded.max_leverage,
              max_entry_deviation_pct=excluded.max_entry_deviation_pct,
              risk_base=excluded.risk_base, enabled=excluded.enabled,
              allow_new_entries=excluded.allow_new_entries
            """,
            (
                account_id,
                str(policy.risk_percent),
                policy.max_leverage,
                str(policy.max_entry_deviation_pct),
                risk_base,
                int(policy.enabled),
                int(policy.allow_new_entries),
            ),
            _skip_cache_invalidation=True,
            _on_commit=(
                (lambda: cache.set_after_commit(account_id, policy)) if cache is not None else None
            ),
        )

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
        """Patch selected policy fields without resetting the other fields.

        The read/validate/update sequence is one transaction so a concurrent
        pause or settings update cannot silently overwrite an unrelated field.
        ``None`` means "leave this field unchanged"; policy values themselves
        are never stored as floats.
        """
        async with self.db.transaction() as conn:
            row = await _conn_fetchone(
                conn, "SELECT * FROM copy_settings WHERE account_id=?", (account_id,)
            )
            if row is None:
                return None

            next_risk = row["risk_percent"] if risk_percent is None else risk_percent
            next_leverage = row["max_leverage"] if max_leverage is None else max_leverage
            next_deviation = (
                row["max_entry_deviation_pct"]
                if max_entry_deviation_pct is None
                else max_entry_deviation_pct
            )
            next_enabled = bool(row["enabled"]) if enabled is None else bool(enabled)
            next_allow = (
                bool(row["allow_new_entries"])
                if allow_new_entries is None
                else bool(allow_new_entries)
            )
            next_risk_base = row["risk_base"] if risk_base is None else str(risk_base)
            policy = RiskPolicy(
                risk_percent=next_risk,
                max_leverage=int(next_leverage),
                max_entry_deviation_pct=next_deviation,
                enabled=next_enabled,
                allow_new_entries=next_allow,
            )
            await _conn_execute(
                conn,
                "UPDATE copy_settings SET risk_percent=?, max_leverage=?, "
                "max_entry_deviation_pct=?, risk_base=?, enabled=?, "
                "allow_new_entries=? WHERE account_id=?",
                (
                    str(policy.risk_percent),
                    policy.max_leverage,
                    str(policy.max_entry_deviation_pct),
                    next_risk_base,
                    int(policy.enabled),
                    int(policy.allow_new_entries),
                    account_id,
                ),
            )
            return policy

    async def patch(self, account_id: str, **changes: Any) -> RiskPolicy | None:
        """Compatibility alias for callers that prefer a generic patch name."""
        return await self.patch_policy(account_id, **changes)

    async def set_allow_new_entries(self, account_id: str, allowed: bool) -> RiskPolicy | None:
        return await self.patch_policy(account_id, allow_new_entries=allowed)

    async def set_enabled(self, account_id: str, enabled: bool) -> RiskPolicy | None:
        return await self.patch_policy(account_id, enabled=enabled)

    async def get_flag(self, key: str) -> str | None:
        cache = getattr(self.db, "_flag_cache", None)
        if cache is not None:
            hit, value = cache.get(key)
            if hit:
                return value
            token = cache.token(key)
        row = await self.db.fetchone("SELECT value FROM app_state WHERE key=?", (key,))
        val = None if row is None else str(row["value"])
        if cache is not None:
            cache.put_if_fresh(key, val, token)
        return val

    async def set_flag(self, key: str, value: str) -> None:
        cache = getattr(self.db, "_flag_cache", None)
        await self.db.execute_write(
            "INSERT INTO app_state(key, value) VALUES (?, ?)"
            " ON CONFLICT(key) DO UPDATE SET value=excluded.value",
            (key, value),
            _skip_cache_invalidation=(key != "degraded"),
            _on_commit=(
                (lambda: cache.set_after_commit(key, str(value)))
                if (cache is not None and key != "degraded")
                else None
            ),
        )
        if key == "degraded":
            # A repeated re-arm inside one episode must not restart the clock.
            previous = await self.get_flag("degraded_active")
            await self.db.execute_write(
                "INSERT INTO app_state(key, value) VALUES ('degraded_active', 'true')"
                " ON CONFLICT(key) DO UPDATE SET value='true'"
            )
            await self.db.execute_write(
                "INSERT INTO app_state(key, value) VALUES ('degraded_reason', ?)"
                " ON CONFLICT(key) DO UPDATE SET value=excluded.value",
                (value,),
            )
            if previous != "true":
                # Stamp the transition: presentation needs the age of the
                # current episode to tell the engine's own fail-closed churn
                # (seconds, self-healing) from a real stall.
                await self.db.execute_write(
                    "INSERT INTO app_state(key, value) VALUES ('degraded_since', ?)"
                    " ON CONFLICT(key) DO UPDATE SET value=excluded.value",
                    (str(int(time.time() * 1000)),),
                )

    async def start_runtime(self, runtime_id: str, now_ms: int) -> None:
        await self.set_flag("ready", "false")
        await self.set_flag("runtime_id", runtime_id)
        await self.set_flag("started_at", str(now_ms))
        await self.set_flag("heartbeat_at", str(now_ms))
        await self.set_flag("degraded_active", "false")
        await self.set_flag("degraded_reason", "")
        await self.set_flag("degraded_since", "")

    async def heartbeat(self, runtime_id: str, now_ms: int) -> bool:
        current = await self.get_flag("runtime_id")
        if current != runtime_id:
            return False
        await self.set_flag("heartbeat_at", str(now_ms))
        return True

    async def clear_degraded(self) -> None:
        await self.set_flag("degraded_active", "false")
        await self.set_flag("degraded_reason", "")
        await self.set_flag("degraded_since", "")


__all__ = ["AccountRepo", "CredentialRepo", "SettingsRepo"]
