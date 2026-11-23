"""Wallet file parsing, --wipe credential/history re-import, and builder approval CLI."""

from __future__ import annotations

import sys
import time
from collections.abc import Callable
from decimal import Decimal, InvalidOperation
from pathlib import Path
from typing import Any

from copytradeaster.config import Settings
from copytradeaster.logging_utils import redact
from copytradeaster.storage.database import Database
from copytradeaster.storage.history import HistoryRepository
from copytradeaster.storage.repositories import (
    AccountRepo,
    AgentValidationRepo,
    CredentialRepo,
    NonceStore,
)

MAX_ABSOLUTE_BUILDER_FEE_RATE = Decimal("0.001")


def parse_wallet_file(path: Path) -> list[dict]:
    """Blocks separated by blank lines. Fields (case-insensitive):
    '<label>' (first line), 'evm adress:', 'api wallet adress:', 'privte key:',
    optional 'main privte key:'. The literal 'adress' typo is part of the format.
    """
    text = path.read_text(encoding="utf-8")
    blocks: list[dict] = []
    current: dict[str, str] | None = None
    for raw_line in text.splitlines():
        line = raw_line.strip()
        if not line:
            continue
        lowered = line.lower()
        if lowered.startswith("evm adress:") and current is not None:
            current["user"] = _after_colon(line)
        elif lowered.startswith("api wallet adress:") and current is not None:
            current["signer_address"] = _after_colon(line)
        elif lowered.startswith("main privte key:") and current is not None:
            current["main_key"] = _after_colon(line)
        elif lowered.startswith("privte key:") and current is not None:
            current["signer_key"] = _after_colon(line)
        else:
            if current is not None and current.get("signer_key"):
                blocks.append(current)
                current = None
            if current is None:
                current = {"label": line}
    if current is not None and current.get("signer_key"):
        blocks.append(current)
    return [b for b in blocks if b.get("user") or b.get("signer_key")]


def _after_colon(line: str) -> str:
    return line.split(":", 1)[1].strip()


async def wipe_account_for_reimport(db: Database, account_id: str, new_user: str) -> None:
    """Clear credentials/validations and reset history cleanly if wallet address changed."""
    existing = await AccountRepo(db).get(account_id)
    await CredentialRepo(db).delete(account_id)
    await AgentValidationRepo(db).delete(account_id)
    if existing is not None and str(existing["user_address"]).casefold() != new_user.casefold():
        await db.execute_write(
            "UPDATE accounts SET user_address=?, enabled=0, identity_source='direct', "
            "builder_address=NULL, builder_name=NULL, builder_max_fee_rate=NULL, "
            "builder_agent_expires_at_ms=NULL, builder_verified_at=NULL, "
            "builder_fee_policy=NULL WHERE id=?",
            (new_user, account_id),
        )
        await HistoryRepository(db).reset_account(account_id)


async def import_wallet(
    path: Path,
    *,
    wipe: bool = False,
    load_settings: Callable[[], Settings],
) -> int:
    from copytradeaster.credentials.service import SqliteCredentials

    blocks = parse_wallet_file(path)
    if not blocks:
        print("no wallet blocks found", file=sys.stderr)
        return 2
    cfg = load_settings()
    imported = 0
    async with Database(cfg.db_path) as db:
        await db.migrate()
        creds = SqliteCredentials(db, cfg.encryption_key_bytes())
        for block in blocks:
            label = block.get("label", "").strip()
            user = block.get("user", "")
            signer_key = block.get("signer_key", "")
            main_key = block.get("main_key")
            if not (label and user and signer_key):
                print(f"skip incomplete block {label!r}", file=sys.stderr)
                continue
            role = "master" if label.lower().startswith("main") else "follower"
            account_id = "main" if role == "master" else label
            if wipe:
                await wipe_account_for_reimport(db, account_id, user)
            await creds.import_identity(
                account_id=account_id,
                user=user,
                signer_private_key_hex=signer_key,
                role=role,
                label=label,
                main_private_key_hex=main_key,
            )
            signer_address = block.get("signer_address", "")
            print(
                f"imported {label}: role={role} user={redact(user)} "
                f"signer={redact(signer_address or '0x0')} main_key={'yes' if main_key else 'no'}"
            )
            imported += 1
    print(f"imported {imported} accounts")
    return 0 if imported == len(blocks) else 1


def summarize_management_response(resp: Any) -> str:
    """Return a non-secret structured summary of an exchange registration response."""
    if isinstance(resp, dict):
        code = resp.get("code")
        if isinstance(code, int):
            return f"code={code}"
        if code is not None and str(code).lstrip("-").isdigit():
            return f"code={code}"
        if "status" in resp and isinstance(resp["status"], (str, int)):
            return f"status={str(resp['status'])[:32]}"
        return "status=ok"
    return "status=ok"


def summarize_cli_error(exc: Exception) -> str:
    """Format an exception without leaking URLs, keys, or raw exchange bodies."""
    code = getattr(exc, "code", None)
    status = getattr(exc, "http_status", None)
    parts = [type(exc).__name__]
    if isinstance(status, int):
        parts.append(f"http={status}")
    if isinstance(code, int):
        parts.append(f"code={code}")
    return " ".join(parts)


def validate_max_fee_rate(raw: str | None) -> str | None:
    if raw is None:
        return None
    try:
        rate = Decimal(str(raw).strip())
    except InvalidOperation as exc:
        raise ValueError("max_fee_rate must be a finite decimal") from exc
    if not rate.is_finite() or rate <= 0 or rate > MAX_ABSOLUTE_BUILDER_FEE_RATE:
        raise ValueError(
            f"max_fee_rate must satisfy 0 < rate <= {format(MAX_ABSOLUTE_BUILDER_FEE_RATE, 'f')}"
        )
    return format(rate, "f")


async def approve_builder(
    accounts: str,
    max_fee_rate: str | None,
    *,
    load_settings: Callable[[], Settings],
) -> int:
    import httpx

    from copytradeaster.aster.management_api import ManagementClient
    from copytradeaster.aster.rate_limits import RateLimits
    from copytradeaster.credentials.service import SqliteCredentials

    validated_rate = validate_max_fee_rate(max_fee_rate)
    cfg = load_settings()
    failures = 0
    async with Database(cfg.db_path) as db:
        await db.migrate()
        creds = SqliteCredentials(db, cfg.encryption_key_bytes())
        await creds.load()
        wanted = (
            None if accounts == "all" else [a.strip() for a in accounts.split(",") if a.strip()]
        )
        targets = creds.account_ids() if wanted is None else wanted
        limiter = RateLimits(
            cfg.weight_limit_per_min, cfg.orders_limit_per_min, cfg.orders_limit_per_10s
        )
        expired_ms = int(time.time() * 1000) + 365 * 24 * 3600 * 1000
        async with httpx.AsyncClient(timeout=httpx.Timeout(15.0)) as http:
            client = ManagementClient(
                http=http,
                base_url=cfg.rest_base_url,
                limiter=limiter,
                identities=creds,
                keys=creds,
                nonces=NonceStore(db),
                cfg=cfg,
            )
            for account_id in targets:
                if not creds.has_main_key(account_id):
                    print(f"[{account_id}] WARN: no main private key - skipped")
                    failures += 1
                    continue
                try:
                    resp = await client.approve_agent(
                        account_id,
                        agent_name=cfg.builder_name,
                        expired_ms=expired_ms,
                        with_builder=bool(cfg.builder_address),
                    )
                    print(f"[{account_id}] approveAgent -> {summarize_management_response(resp)}")
                    resp2 = await client.approve_builder(account_id, max_fee_rate=validated_rate)
                    print(
                        f"[{account_id}] approveBuilder -> {summarize_management_response(resp2)}"
                    )
                except Exception as exc:  # noqa: BLE001 - report and continue
                    print(f"[{account_id}] FAILED: {summarize_cli_error(exc)}")
                    failures += 1
    return 1 if failures else 0


__all__ = [
    "MAX_ABSOLUTE_BUILDER_FEE_RATE",
    "approve_builder",
    "import_wallet",
    "parse_wallet_file",
    "summarize_cli_error",
    "summarize_management_response",
    "validate_max_fee_rate",
    "wipe_account_for_reimport",
]
