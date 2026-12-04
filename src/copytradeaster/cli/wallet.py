"""Wallet file parsing, --wipe credential/history re-import, and builder approval CLI."""

from __future__ import annotations

import sys
import time
from collections.abc import Callable
from pathlib import Path
from typing import Any

from copytradeaster.config import Settings
from copytradeaster.domain.coercion import MAX_BUILDER_FEE_RATE, validate_builder_fee_rate
from copytradeaster.logging_utils import redact
from copytradeaster.storage.database import Database
from copytradeaster.storage.history import HistoryRepository
from copytradeaster.storage.repositories import (
    AccountRepo,
    AgentValidationRepo,
    CredentialRepo,
    NonceStore,
)

MAX_ABSOLUTE_BUILDER_FEE_RATE = MAX_BUILDER_FEE_RATE
# Literal 'adress'/'privte' spellings are part of the legacy wallet.txt format.
_WALLET_KEYS = (
    ("evm adress:", "user"),
    ("api wallet adress:", "signer_address"),
    ("main privte key:", "main_key"),
    ("privte key:", "signer_key"),
)
_WIPE_SQL = (
    "UPDATE accounts SET user_address=?, enabled=0, identity_source='direct', "
    "builder_address=NULL, builder_name=NULL, builder_max_fee_rate=NULL, "
    "builder_agent_expires_at_ms=NULL, builder_verified_at=NULL, builder_fee_policy=NULL WHERE id=?"
)


def parse_wallet_file(path: Path) -> list[dict[str, str]]:
    """Parse blank-line-separated wallet blocks from a wallet.txt file."""
    blocks: list[dict[str, str]] = []
    cur: dict[str, str] | None = None
    for raw in path.read_text(encoding="utf-8").splitlines():
        if not (line := raw.strip()):
            continue
        low = line.lower()
        if cur is not None and (k := next((k for p, k in _WALLET_KEYS if low.startswith(p)), "")):
            cur[k] = line.split(":", 1)[1].strip()
            continue
        if cur is not None and cur.get("signer_key"):
            blocks.append(cur)
            cur = None
        cur = cur or {"label": line}
    if cur is not None and cur.get("signer_key"):
        blocks.append(cur)
    return [b for b in blocks if b.get("user") or b.get("signer_key")]


async def import_wallet(
    path: Path, *, wipe: bool = False, load_settings: Callable[[], Settings]
) -> int:
    from copytradeaster.credentials.service import SqliteCredentials

    if not (blocks := parse_wallet_file(path)):
        print("no wallet blocks found", file=sys.stderr)
        return 2
    cfg, imported = load_settings(), 0
    async with Database(cfg.db_path) as db:
        await db.migrate()
        creds = SqliteCredentials(db, cfg.encryption_key_bytes())
        for b in blocks:
            label, user = b.get("label", "").strip(), b.get("user", "")
            skey, mkey = b.get("signer_key", ""), b.get("main_key")
            if not (label and user and skey):
                print(f"skip incomplete block {label!r}", file=sys.stderr)
                continue
            role = "master" if label.lower().startswith("main") else "follower"
            aid = "main" if role == "master" else label
            if wipe:
                existing = await AccountRepo(db).get(aid)
                await CredentialRepo(db).delete(aid)
                await AgentValidationRepo(db).delete(aid)
                if existing and str(existing["user_address"]).casefold() != user.casefold():
                    await db.execute_write(_WIPE_SQL, (user, aid))
                    await HistoryRepository(db).reset_account(aid)
            await creds.import_identity(aid, user, skey, role, label, main_private_key_hex=mkey)
            sg, u = redact(b.get("signer_address", "") or "0x0"), redact(user)
            mk = "yes" if mkey else "no"
            print(f"imported {label}: role={role} user={u} signer={sg} main_key={mk}")
            imported += 1
    print(f"imported {imported} accounts")
    return 0 if imported == len(blocks) else 1


def summarize_management_response(resp: Any) -> str:
    """Return a non-secret structured summary of an exchange registration response."""
    if not isinstance(resp, dict):
        return "status=ok"
    if isinstance(c := resp.get("code"), int) or (c is not None and str(c).lstrip("-").isdigit()):
        return f"code={c}"
    st = resp.get("status")
    return f"status={str(st)[:32]}" if isinstance(st, (str, int)) else "status=ok"


def summarize_cli_error(exc: Exception) -> str:
    """Format an exception without leaking URLs, keys, or raw exchange bodies."""
    parts = [type(exc).__name__]
    for label, attr in (("http", "http_status"), ("code", "code")):
        if isinstance(v := getattr(exc, attr, None), int):
            parts.append(f"{label}={v}")
    return " ".join(parts)


def validate_max_fee_rate(raw: str | None) -> str | None:
    if raw is None:
        return None
    try:
        return format(validate_builder_fee_rate(raw, allow_zero=False), "f")
    except (TypeError, ValueError) as exc:
        raise ValueError(f"max_fee_rate must satisfy 0 < rate <= {MAX_BUILDER_FEE_RATE:f}") from exc


async def approve_builder(
    accounts: str, max_fee_rate: str | None, *, load_settings: Callable[[], Settings]
) -> int:
    import httpx

    from copytradeaster.aster.management_api import ManagementClient
    from copytradeaster.aster.rate_limits import RateLimits
    from copytradeaster.credentials.service import SqliteCredentials

    rate, cfg, failures = validate_max_fee_rate(max_fee_rate), load_settings(), 0
    async with Database(cfg.db_path) as db:
        await db.migrate()
        creds = SqliteCredentials(db, cfg.encryption_key_bytes())
        await creds.load()
        targets = (
            creds.account_ids()
            if accounts == "all"
            else [a.strip() for a in accounts.split(",") if a.strip()]
        )
        lim = RateLimits(
            cfg.weight_limit_per_min, cfg.orders_limit_per_min, cfg.orders_limit_per_10s
        )
        exp_ms = int(time.time() * 1000) + 365 * 86_400_000
        async with httpx.AsyncClient(timeout=httpx.Timeout(15.0)) as http:
            cli = ManagementClient(http, cfg.rest_base_url, lim, creds, creds, NonceStore(db), cfg)
            for aid in targets:
                if not creds.has_main_key(aid):
                    print(f"[{aid}] WARN: no main private key - skipped")
                    failures += 1
                    continue
                try:
                    r1 = await cli.approve_agent(
                        aid,
                        agent_name=cfg.builder_name,
                        expired_ms=exp_ms,
                        with_builder=bool(cfg.builder_address),
                    )
                    print(f"[{aid}] approveAgent -> {summarize_management_response(r1)}")
                    r2 = await cli.approve_builder(aid, max_fee_rate=rate)
                    print(f"[{aid}] approveBuilder -> {summarize_management_response(r2)}")
                except Exception as exc:
                    print(f"[{aid}] FAILED: {summarize_cli_error(exc)}")
                    failures += 1
    return 1 if failures else 0
