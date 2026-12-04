"""Boot hygiene checks, shadow boot guard, and follower lifecycle management."""

from __future__ import annotations

import os
from contextlib import asynccontextmanager, suppress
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
    """Disable core dumps (SEC-18) so decrypted keys never land in a crash dump."""
    with suppress(ImportError, OSError, ValueError):
        import resource

        resource.setrlimit(resource.RLIMIT_CORE, (0, 0))


def _dedup(paths) -> list[Path]:
    seen, out = set(), []
    for p in paths:
        if p.exists() and (res := p.resolve()) not in seen:
            seen.add(res)
            out.append(p)
    return out


def check_mainnet_file_hygiene(cfg: Settings) -> None:
    """Fail closed on mainnet (SEC-10) on loose secret/DB modes or plaintext wallet*.txt."""
    db, viol = Path(cfg.db_path), []
    if os.name == "posix":
        wal, shm = db.with_name(f"{db.name}-wal"), db.with_name(f"{db.name}-shm")
        cands = (db, wal, shm, Path(".env"), Path(cfg.telegram_bot_key_file))
        for p in _dedup(cands):
            if (m := p.stat().st_mode) & 0o077:
                viol.append(f"insecure-mode:{p.name}:{oct(m & 0o777)}")
    dirs = (Path("."), Path("data"), db.parent)
    wallets = [w for d in dirs if d.is_dir() for w in sorted(d.glob("wallet*.txt")) if w.is_file()]
    viol.extend(f"plaintext-wallet:{w.name}" for w in _dedup(wallets))
    if viol:
        raise RuntimeError(f"mainnet preflight file hygiene: {','.join(viol)}")


def _is_shadow(row: Any) -> bool:
    return (
        str(row["role"]) == "follower"
        and int(row["enabled"] or 0) != 0
        and str(row["execution_mode"] or "REAL") == "SHADOW"
    )


def validate_shadow_boot(cfg: Settings, accounts: Any) -> None:
    """Fail closed for enabled SHADOW accounts and preserve disabled restarts."""
    main = next((r for r in accounts if str(r["id"]) == "main"), None)
    if main is not None and str(main["execution_mode"] or "REAL") != "REAL":
        raise RuntimeError("main account must always use execution_mode=REAL")
    if not any(_is_shadow(r) for r in accounts):
        return
    if not cfg.shadow_accounts_enabled:
        raise RuntimeError("SHADOW accounts found but CT_SHADOW_ACCOUNTS_ENABLED is false")
    bad_rest = str(cfg.rest_base_url).rstrip("/") != TESTNET_REST_URL
    if bad_rest or str(cfg.ws_user_base).rstrip("/") != TESTNET_WS_URL:
        msg = "enabled SHADOW accounts require the official Aster testnet REST/WS URLs"
        raise RuntimeError(msg)


@dataclass(slots=True)
class FollowerLifecycle:
    """Locked application boundary for follower replacement and disconnect workflows."""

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
        actual, aid = await self.snapshot(), self.runtime.account_id
        if any(p.qty != 0 for p in actual.positions.values()):
            raise RuntimeError(f"follower {aid!r} is not flat")
        if actual.open_orders:
            raise RuntimeError(f"follower {aid!r} has open orders")
        if any(str(r["account_id"]) == aid for r in await self.app.commands.in_flight()):
            raise RuntimeError(f"follower {aid!r} has in-flight commands")
        self._safe_to_remove = True

    async def publish_replacement(self, replacement: FollowerRuntime) -> FollowerRuntime:
        self._require_active()
        if replacement.account_id != self.runtime.account_id:
            raise ValueError("replacement account_id must match the lifecycle account")
        return await self.app.follower_registry.publish_replacement(
            replacement, expected=self.runtime
        )

    async def unpublish_after_commit(self) -> FollowerRuntime:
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
    if not int(row["enabled"] or 0):
        raise ValueError(f"cannot publish disabled account {row['id']!r}")
    aid, mode = str(row["id"]), str(row["execution_mode"] or "REAL")
    if mode != "SHADOW":
        return new_real_follower_runtime(app, aid)
    validate_shadow_boot(app.cfg, [row])
    app.shadow_exchange.add_account(aid)
    return FollowerRuntime(aid, app.shadow_exchange, None, execution_mode=mode)


def new_real_follower_runtime(app: Any, account_id: str) -> FollowerRuntime:
    if not isinstance(account_id, str) or not account_id:
        raise ValueError("account_id is required")
    return FollowerRuntime(account_id, app._make_client(), None, execution_mode="REAL")


async def register_follower(app: Any, account_id: str) -> FollowerRuntime:
    if app.follower_registry.get(account_id) is not None:
        raise ValueError(f"follower {account_id!r} already registered; use follower_lifecycle()")
    q = "SELECT * FROM accounts WHERE id=? AND role='follower' AND enabled=1"
    if (row := await app.db.fetchone(q, (account_id,))) is None:
        raise KeyError(f"enabled follower account {account_id!r} not found")
    rt = app.runtime_for_row(row)
    await app.follower_registry.publish_new(rt)
    return rt


async def unregister_follower(app: Any, account_id: str) -> FollowerRuntime | None:
    if app.follower_registry.get(account_id) is None:
        return None
    async with app.follower_lifecycle(account_id) as lc:
        return await lc.remove_when_safe()


@asynccontextmanager
async def follower_lifecycle_cm(app: Any, account_id: str):
    if (rt := app.follower_registry.get(account_id)) is None:
        raise KeyError(f"follower runtime {account_id!r} not found")
    async with rt.lock, app.executor.mutation_context(account_id):
        if app.follower_registry.get(account_id) is not rt:
            raise RuntimeError(f"follower {account_id!r} changed before lifecycle lock")
        lc = FollowerLifecycle(app, rt)
        lc._active = True
        try:
            yield lc
        finally:
            lc._active = lc._safe_to_remove = False
