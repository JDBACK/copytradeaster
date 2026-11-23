"""Boot hygiene checks, shadow boot guard, and follower lifecycle management.

Extracted from ``app.py`` so account-lifecycle CAS operations, shadow boot
validation, core-dump hardening (SEC-18), and mainnet file hygiene (SEC-10)
live in a small, self-contained module.
"""

from __future__ import annotations

import os
from contextlib import asynccontextmanager
from dataclasses import dataclass, field
from pathlib import Path
from typing import TYPE_CHECKING, Any

from copytradeaster.config import Settings
from copytradeaster.trading.coordinator import FollowerRuntime

if TYPE_CHECKING:
    from copytradeaster.app import App

TESTNET_REST_URL = "https://fapi.asterdex-testnet.com"
TESTNET_WS_URL = "wss://fstream.asterdex-testnet.com/ws"


def disable_core_dumps() -> None:
    """Disable core dumps defensively so decrypted keys never land in a crash dump."""
    try:
        import resource

        resource.setrlimit(resource.RLIMIT_CORE, (0, 0))
    except (ImportError, OSError, ValueError):
        return


def check_mainnet_file_hygiene(cfg: Settings) -> None:
    """Fail closed on mainnet if secret/DB files are group/world-readable or wallet*.txt exists."""
    violations: list[str] = []
    if os.name == "posix":
        db_path = Path(cfg.db_path)
        sensitive_paths = [
            db_path,
            db_path.with_name(f"{db_path.name}-wal"),
            db_path.with_name(f"{db_path.name}-shm"),
            Path(".env"),
            Path(cfg.telegram_bot_key_file),
        ]
        seen_paths: set[Path] = set()
        for candidate in sensitive_paths:
            if not candidate.exists():
                continue
            resolved = candidate.resolve()
            if resolved in seen_paths:
                continue
            seen_paths.add(resolved)
            mode = candidate.stat().st_mode
            if mode & 0o077:
                violations.append(f"insecure-mode:{candidate.name}:{oct(mode & 0o777)}")

    wallet_dirs = [Path("."), Path("data"), Path(cfg.db_path).parent]
    seen_wallets: set[Path] = set()
    for directory in wallet_dirs:
        if not directory.is_dir():
            continue
        for wallet_file in sorted(directory.glob("wallet*.txt")):
            if not wallet_file.is_file():
                continue
            resolved = wallet_file.resolve()
            if resolved in seen_wallets:
                continue
            seen_wallets.add(resolved)
            violations.append(f"plaintext-wallet:{wallet_file.name}")

    if violations:
        raise RuntimeError(f"mainnet preflight file hygiene: {','.join(violations)}")


def validate_shadow_boot(cfg: Settings, accounts: Any) -> None:
    """Fail closed for enabled SHADOW accounts and preserve disabled restarts."""
    main_row = next((row for row in accounts if str(row["id"]) == "main"), None)
    if main_row is not None and str(main_row["execution_mode"] or "REAL") != "REAL":
        raise RuntimeError("main account must always use execution_mode=REAL")

    shadow_rows = [
        row
        for row in accounts
        if str(row["role"]) == "follower"
        and int(row["enabled"] or 0)
        and str(row["execution_mode"] or "REAL") == "SHADOW"
    ]
    if not shadow_rows:
        return
    if not cfg.shadow_accounts_enabled:
        raise RuntimeError("SHADOW accounts found but CT_SHADOW_ACCOUNTS_ENABLED is false")
    rest = str(cfg.rest_base_url).rstrip("/")
    ws = str(cfg.ws_user_base).rstrip("/")
    if rest != TESTNET_REST_URL or ws != TESTNET_WS_URL:
        raise RuntimeError(
            "enabled SHADOW accounts require the official Aster testnet REST/WS URLs"
        )


@dataclass(slots=True)
class FollowerLifecycle:
    """Locked application boundary for replacement/disconnect workflows."""

    app: App
    runtime: FollowerRuntime
    _active: bool = field(default=False, init=False, repr=False)
    _safe_to_remove: bool = field(default=False, init=False, repr=False)

    def _require_active(self) -> None:
        if not self._active:
            raise RuntimeError("follower lifecycle context is not active")

    async def snapshot(self):
        self._require_active()
        return await self.app.coordinator.snapshot_follower_locked(self.runtime)

    async def assert_safe_to_remove(self) -> None:
        self._require_active()
        self._safe_to_remove = False
        actual = await self.snapshot()
        if any(position.qty != 0 for position in actual.positions.values()):
            raise RuntimeError(f"follower {self.runtime.account_id!r} is not flat")
        if actual.open_orders:
            raise RuntimeError(f"follower {self.runtime.account_id!r} has open orders")
        in_flight = await self.app.commands.in_flight()
        if any(str(row["account_id"]) == self.runtime.account_id for row in in_flight):
            raise RuntimeError(f"follower {self.runtime.account_id!r} has in-flight commands")
        self._safe_to_remove = True

    async def publish_replacement(self, replacement: FollowerRuntime) -> FollowerRuntime:
        self._require_active()
        if replacement.account_id != self.runtime.account_id:
            raise ValueError("replacement account_id must match the lifecycle account")
        return await self.app.follower_registry.publish_replacement(
            replacement, expected=self.runtime
        )

    async def unpublish_after_commit(self) -> FollowerRuntime:
        """CAS-unpublish after the caller's durable/cache commit."""
        self._require_active()
        if not self._safe_to_remove:
            raise RuntimeError("unpublish_after_commit requires a successful assert_safe_to_remove")
        self._safe_to_remove = False
        return await self.app.follower_registry.unpublish(
            self.runtime.account_id, expected=self.runtime
        )

    async def remove_when_safe(self) -> FollowerRuntime:
        await self.assert_safe_to_remove()
        return await self.unpublish_after_commit()


def runtime_for_row(app: Any, row: Any) -> FollowerRuntime:
    """Build the public runtime adapter for an enabled account row."""
    if not int(row["enabled"] or 0):
        raise ValueError(f"cannot publish disabled account {row['id']!r}")
    account_id = str(row["id"])
    execution_mode = str(row["execution_mode"] or "REAL")
    if execution_mode == "SHADOW":
        validate_shadow_boot(app.cfg, [row])
        app.shadow_exchange.add_account(account_id)
        client = app.shadow_exchange
    else:
        return new_real_follower_runtime(app, account_id)
    return FollowerRuntime(
        account_id=account_id,
        client=client,
        identity=None,
        execution_mode=execution_mode,
    )


def new_real_follower_runtime(app: Any, account_id: str) -> FollowerRuntime:
    """Build a REAL runtime whose client resolves encrypted cache on use."""
    if not isinstance(account_id, str) or not account_id:
        raise ValueError("account_id is required")
    return FollowerRuntime(
        account_id=account_id,
        client=app._make_client(),
        identity=None,
        execution_mode="REAL",
    )


async def register_follower(app: Any, account_id: str) -> FollowerRuntime:
    if app.follower_registry.get(account_id) is not None:
        raise ValueError(f"follower {account_id!r} already registered; use follower_lifecycle()")
    row = await app.db.fetchone(
        "SELECT * FROM accounts WHERE id=? AND role='follower' AND enabled=1",
        (account_id,),
    )
    if row is None:
        raise KeyError(f"enabled follower account {account_id!r} not found")
    runtime = app.runtime_for_row(row)
    await app.follower_registry.publish_new(runtime)
    return runtime


async def unregister_follower(app: Any, account_id: str) -> FollowerRuntime | None:
    if app.follower_registry.get(account_id) is None:
        return None
    async with app.follower_lifecycle(account_id) as lifecycle:
        return await lifecycle.remove_when_safe()


async def replace_follower(
    app: Any, account_id: str, replacement: FollowerRuntime | None = None
) -> FollowerRuntime:
    row = await app.db.fetchone(
        "SELECT * FROM accounts WHERE id=? AND role='follower' AND enabled=1",
        (account_id,),
    )
    if row is None:
        raise KeyError(f"enabled follower account {account_id!r} not found")
    new_runtime = replacement or app.runtime_for_row(row)
    async with app.follower_lifecycle(account_id) as lifecycle:
        await lifecycle.publish_replacement(new_runtime)
    return new_runtime


@asynccontextmanager
async def follower_lifecycle_cm(app: Any, account_id: str):
    """Hold follower then executor locks for DB/cache + registry lifecycle work."""
    runtime = app.follower_registry.get(account_id)
    if runtime is None:
        raise KeyError(f"follower runtime {account_id!r} not found")
    async with runtime.lock, app.executor.mutation_context(account_id):
        if app.follower_registry.get(account_id) is not runtime:
            raise RuntimeError(f"follower {account_id!r} changed before lifecycle lock")
        lifecycle = FollowerLifecycle(app, runtime)
        lifecycle._active = True
        try:
            yield lifecycle
        finally:
            lifecycle._active = False
            lifecycle._safe_to_remove = False


__all__ = [
    "FollowerLifecycle",
    "TESTNET_REST_URL",
    "TESTNET_WS_URL",
    "check_mainnet_file_hygiene",
    "disable_core_dumps",
    "follower_lifecycle_cm",
    "new_real_follower_runtime",
    "register_follower",
    "replace_follower",
    "runtime_for_row",
    "unregister_follower",
    "validate_shadow_boot",
]
