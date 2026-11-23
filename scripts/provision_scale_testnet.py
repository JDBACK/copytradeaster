"""Provision an isolated Aster Testnet scale database with N real wallets.

Creates a dedicated 0600 SQLite database (default:
``data/scale-30real-YYYYMMDD.sqlite3``) containing optional cloned REAL
accounts (e.g., ``main`` and a USDT-only-fee follower) plus N newly generated
Aster Testnet wallets provisioned through the proven 4-step protocol:

1. ``POST /fapi/v3/approveAgent`` (camelCase params + combined Builder fields,
   EIP-712 ``ApproveAgent``, domain ``AsterSignTransaction``, chainId 56) FIRST
   so the Aster backend recognizes the address before faucet access.
2. ``GET /bapi/futures/v1/public/future/faucet/info`` with web headers.
3. ``POST /bapi/futures/v1/public/future/faucet/claim`` signed with EIP-712
   ``ClaimTestnetToken`` (domain ``Aster``, chainId 56) -> credits 1000 USDT +
   1000 ASTER.
4. Signed V3 verification (``/fapi/v3/agent``, ``/fapi/v3/builder``,
   ``/fapi/v3/balance``, ``/fapi/v3/positionSide/dual`` normalization,
   ``/fapi/v3/multiAssetsMargin``).

Security & safety invariants:
- Fail-closed testnet-only: refuses ``allow_mainnet=True`` or non-testnet URLs.
- Zero plaintext ``wallet*.txt`` files are ever written; private keys live ONLY
  as AES-256-GCM blobs in the 0600 SQLite database and are never printed.
- Resumable: re-running against the same ``--db`` skips already-verified
  accounts and resumes partially provisioned accounts without regenerating keys.
- Source databases passed to ``--clone-account`` are opened read-only.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import os
import random
import re
import sqlite3
import time
from dataclasses import asdict, dataclass
from datetime import UTC, datetime
from decimal import Decimal
from pathlib import Path
from typing import Any

import httpx
from eth_account import Account
from eth_account.messages import encode_typed_data

from copytradeaster.aster.management_api import ManagementError, post_signed_registration
from copytradeaster.aster.rate_limits import RateLimits
from copytradeaster.aster.signing import (
    next_nonce,
    recover_registration,
    registration_typed_data,
)
from copytradeaster.aster.trading_api import AsterClient, AsterError
from copytradeaster.config import Settings
from copytradeaster.credentials.service import SqliteCredentials
from copytradeaster.domain.models import RiskPolicy
from copytradeaster.storage.database import Database
from copytradeaster.storage.repositories import (
    AccountRepo,
    AgentValidation,
    AgentValidationRepo,
    NonceStore,
    SettingsRepo,
    TelegramUserRepo,
)

FAUCET_BASE_URL = "https://www.asterdex-testnet.com"
FAUCET_INFO_PATH = "/bapi/futures/v1/public/future/faucet/info"
FAUCET_CLAIM_PATH = "/bapi/futures/v1/public/future/faucet/claim"
FAUCET_HEADERS = {
    "Clienttype": "web",
    "subclienttype": "pc",
    "Origin": FAUCET_BASE_URL,
    "Referer": f"{FAUCET_BASE_URL}/en/faucet",
}
FAUCET_EIP712_DOMAIN_NAME = "Aster"
FAUCET_EIP712_VERSION = "1"
ZERO_VERIFYING_CONTRACT = "0x0000000000000000000000000000000000000000"
REGISTRATION_CHAIN_ID = 56
DEFAULT_COUNT = 28
MAX_COUNT = 35
DEFAULT_CONCURRENCY = 3
MAX_CONCURRENCY = 5
DEFAULT_AGENT_EXPIRY_DAYS = 180
DEFAULT_MAX_ENTRY_DEVIATION_PCT = Decimal("0.05")
DEFAULT_FAUCET_USDT = "1000"
DEFAULT_FAUCET_ASTER = "1000"
MIN_FUNDED_USDT = Decimal("100")

_QUERY_STRING_RE = re.compile(r"\?[^\s\"'<>]+")
_SENSITIVE_KV_RE = re.compile(
    r"(?i)\b(signature|initdata|private_key|main_key|signer_key|ticket|listenkey)=([^&\s\"',}]+)"
)
_BOT_TOKEN_RE = re.compile(r"bot\d+:[A-Za-z0-9_-]+")
_LONG_HEX_RE = re.compile(r"(?:0x)?[0-9a-fA-F]{32,}")


def sanitize_error_text(text: str, *, max_len: int = 160) -> str:
    """Strip query strings, signatures, tokens and long hex blobs from error text."""
    cleaned = _QUERY_STRING_RE.sub("?<redacted>", text)
    cleaned = _SENSITIVE_KV_RE.sub(r"\1=<redacted>", cleaned)
    cleaned = _BOT_TOKEN_RE.sub("bot<redacted>", cleaned)
    cleaned = _LONG_HEX_RE.sub("<hex>", cleaned)
    cleaned = " ".join(cleaned.split())
    return cleaned[:max_len]


def sanitize_error_message(exc: BaseException) -> str:
    """Render an exception safely for stdout and --report JSON without leaking secrets."""
    name = type(exc).__name__
    if isinstance(exc, AsterError):
        detail = sanitize_error_text(exc.msg)
        return f"{name}(code={exc.code}, http={exc.http_status}): {detail}"
    if isinstance(exc, ManagementError):
        detail = sanitize_error_text(exc.msg)
        return f"{name}(code={exc.code}): {detail}"
    if isinstance(exc, httpx.HTTPStatusError):
        status = exc.response.status_code if exc.response is not None else "unknown"
        return f"{name}(http={status})"
    if isinstance(exc, httpx.HTTPError):
        return name
    return f"{name}: {sanitize_error_text(str(exc))}"


def _write_private_json(path: Path, payload: dict[str, Any]) -> None:
    """Atomically write JSON report with owner-only 0600 permissions."""
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    tmp_path = path.with_name(f".{path.name}.{os.getpid()}.tmp")
    fd = os.open(tmp_path, os.O_CREAT | os.O_TRUNC | os.O_WRONLY, 0o600)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            handle.write(json.dumps(payload, indent=2, sort_keys=True))
        os.chmod(tmp_path, 0o600)
        os.replace(tmp_path, path)
        os.chmod(path, 0o600)
    except BaseException:
        if tmp_path.exists():
            tmp_path.unlink()
        raise


@dataclass(slots=True)
class ProvisionOutcome:
    account_id: str
    role: str
    status: str
    user_masked: str
    signer_masked: str | None = None
    usdt_balance: str | None = None
    aster_balance: str | None = None
    builder_verified: bool | None = None
    position_mode: str | None = None
    multi_assets: bool | None = None
    telegram_user_id: int | None = None
    note: str | None = None


def ensure_testnet_settings(cfg: Settings) -> Settings:
    """Fail closed unless settings strictly target Aster Testnet."""
    if cfg.allow_mainnet or not cfg.is_testnet:
        raise SystemExit(
            "REFUSED: provision_scale_testnet.py is strictly testnet-only "
            f"(rest_base_url={cfg.rest_base_url!r}, allow_mainnet={cfg.allow_mainnet!r})."
        )
    if "testnet" not in cfg.rest_base_url.lower() or "testnet" not in cfg.ws_user_base.lower():
        raise SystemExit(
            "REFUSED: both REST and WS endpoints must be Aster Testnet URLs "
            f"(rest={cfg.rest_base_url!r}, ws={cfg.ws_user_base!r})."
        )
    return cfg


def mask_address(address: str | None) -> str:
    """Return a non-sensitive masked EVM address (e.g. ``0x1234…abcd``)."""
    if not address:
        return "—"
    cleaned = address.strip()
    if len(cleaned) <= 10:
        return cleaned
    return f"{cleaned[:6]}…{cleaned[-4:]}"


def parse_clone_spec(raw: str) -> tuple[Path, str]:
    """Parse ``<src_db>:<account_id>`` using the last colon so paths stay intact."""
    text = raw.strip()
    if ":" not in text:
        raise ValueError(f"invalid --clone-account spec {raw!r}; expected <src_db>:<account_id>")
    db_part, account_id = text.rsplit(":", 1)
    db_path = Path(db_part.strip())
    account = account_id.strip()
    if not str(db_path) or not account:
        raise ValueError(f"invalid --clone-account spec {raw!r}; expected <src_db>:<account_id>")
    return db_path, account


def plan_scale_account_ids(count: int, prefix: str = "scale-f") -> list[str]:
    """Generate deterministic scale follower IDs bounded to [0, MAX_COUNT]."""
    if count < 0 or count > MAX_COUNT:
        raise ValueError(f"--count must be in 0..{MAX_COUNT}, got {count}")
    cleaned = prefix.strip()
    if not cleaned:
        raise ValueError("--prefix must be non-empty")
    return [f"{cleaned}{index:02d}" for index in range(1, count + 1)]


def build_approve_agent_params(
    *,
    user_address: str,
    signer_address: str,
    agent_name: str,
    expired_ms: int,
    nonce: int,
    builder_address: str = "",
    max_fee_rate: str = "",
    builder_name: str = "",
    aster_chain: str = "Testnet",
) -> dict[str, Any]:
    """Build exact camelCase ApproveAgent (+ optional Builder) registration params."""
    params: dict[str, Any] = {
        "agentName": agent_name,
        "agentAddress": signer_address,
        "expired": int(expired_ms),
        "canSpotTrade": False,
        "canPerpTrade": True,
        "canWithdraw": False,
    }
    if builder_address.strip():
        params["builder"] = builder_address.strip()
        params["maxFeeRate"] = max_fee_rate.strip()
        params["builderName"] = builder_name.strip()
    params["asterChain"] = aster_chain
    params["user"] = user_address
    params["nonce"] = int(nonce)
    return params


def sign_approve_agent_submission(
    params: dict[str, Any],
    main_private_key_hex: str,
    *,
    chain_id: int = REGISTRATION_CHAIN_ID,
) -> dict[str, Any]:
    """Sign ApproveAgent params with the main wallet and verify local recovery."""
    typed_data = registration_typed_data(params, "ApproveAgent", chain_id=chain_id)
    signed = Account.sign_message(typed_data, main_private_key_hex)
    sig_hex = signed.signature.hex().removeprefix("0x")
    recovered = recover_registration(params, sig_hex, "ApproveAgent", chain_id=chain_id)
    expected_user = str(params["user"])
    if recovered.lower() != expected_user.lower():
        raise RuntimeError("ApproveAgent signature self-verification failed")
    submitted: dict[str, Any] = dict(params)
    submitted["signature"] = sig_hex
    submitted["signatureChainId"] = str(chain_id)
    return submitted


def build_faucet_claim_typed_data(
    nonce_ms: int,
    *,
    aster_amount: str = DEFAULT_FAUCET_ASTER,
    usdt_amount: str = DEFAULT_FAUCET_USDT,
    chain_id: int = REGISTRATION_CHAIN_ID,
) -> tuple[dict[str, Any], dict[str, list[dict[str, str]]], dict[str, Any]]:
    """Build the Aster Testnet faucet EIP-712 ClaimTestnetToken components."""
    domain_data: dict[str, Any] = {
        "name": FAUCET_EIP712_DOMAIN_NAME,
        "version": FAUCET_EIP712_VERSION,
        "chainId": chain_id,
        "verifyingContract": ZERO_VERIFYING_CONTRACT,
    }
    message_types: dict[str, list[dict[str, str]]] = {
        "ClaimTestnetToken": [
            {"name": "AsterChain", "type": "string"},
            {"name": "AsterAmount", "type": "string"},
            {"name": "USDTAmount", "type": "string"},
            {"name": "Nonce", "type": "uint256"},
        ]
    }
    message_data: dict[str, Any] = {
        "AsterChain": "Testnet",
        "AsterAmount": str(aster_amount),
        "USDTAmount": str(usdt_amount),
        "Nonce": int(nonce_ms),
    }
    return domain_data, message_types, message_data


def sign_faucet_claim_payload(
    main_address: str,
    main_private_key_hex: str,
    nonce_ms: int,
    *,
    aster_amount: str = DEFAULT_FAUCET_ASTER,
    usdt_amount: str = DEFAULT_FAUCET_USDT,
    chain_id: int = REGISTRATION_CHAIN_ID,
) -> dict[str, Any]:
    """Produce the signed JSON body for POST /bapi/futures/v1/public/future/faucet/claim."""
    domain_data, message_types, message_data = build_faucet_claim_typed_data(
        nonce_ms,
        aster_amount=aster_amount,
        usdt_amount=usdt_amount,
        chain_id=chain_id,
    )
    signable = encode_typed_data(
        domain_data=domain_data,
        message_types=message_types,
        message_data=message_data,
    )
    signed = Account.sign_message(signable, main_private_key_hex)
    sig_hex = signed.signature.hex()
    if not sig_hex.startswith("0x"):
        sig_hex = f"0x{sig_hex}"
    return {
        "address": main_address,
        "nonce": int(nonce_ms),
        "signatureChainId": chain_id,
        "signature": sig_hex,
    }


def _chmod_db_private(db_path: Path) -> None:
    """Enforce owner-only 0600 on SQLite DB and WAL/SHM sidecar files."""
    for candidate in (
        db_path,
        db_path.with_name(db_path.name + "-wal"),
        db_path.with_name(db_path.name + "-shm"),
    ):
        if candidate.exists():
            os.chmod(candidate, 0o600)


def _prepare_private_db_path(db_path: Path) -> None:
    db_path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    if not db_path.exists():
        fd = os.open(db_path, os.O_CREAT | os.O_EXCL | os.O_RDWR, 0o600)
        os.close(fd)
    _chmod_db_private(db_path)


def _read_source_account_readonly(src_db: Path, account_id: str) -> dict[str, Any]:
    """Inspect a source SQLite database strictly read-only."""
    if not src_db.exists():
        raise FileNotFoundError(f"source database does not exist: {src_db}")
    conn = sqlite3.connect(f"file:{src_db}?mode=ro", uri=True)
    conn.row_factory = sqlite3.Row
    try:
        account_row = conn.execute("SELECT * FROM accounts WHERE id = ?", (account_id,)).fetchone()
        if account_row is None:
            raise KeyError(f"account {account_id!r} not found in {src_db}")
        cred_row = conn.execute(
            "SELECT encrypted, algo, updated_at FROM credentials WHERE account_id = ?",
            (account_id,),
        ).fetchone()
        if cred_row is None:
            raise KeyError(f"encrypted credentials for {account_id!r} not found in {src_db}")
        settings_row = conn.execute(
            "SELECT risk_percent, max_leverage, max_entry_deviation_pct, risk_base, "
            "enabled, allow_new_entries FROM copy_settings WHERE account_id = ?",
            (account_id,),
        ).fetchone()
        validation_row = None
        has_validations = conn.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name='agent_validations'"
        ).fetchone()
        if has_validations is not None:
            validation_row = conn.execute(
                "SELECT signer_address, can_read, can_perp_trade, can_withdraw, "
                "expired_ms, ip_whitelist, status, checked_at, last_error_code "
                "FROM agent_validations WHERE account_id = ?",
                (account_id,),
            ).fetchone()
        return {
            "account": dict(account_row),
            "credential": {
                "encrypted": bytes(cred_row["encrypted"]),
                "algo": str(cred_row["algo"] or "AESGCM-v1"),
                "updated_at": str(cred_row["updated_at"] or datetime.now(UTC).isoformat()),
            },
            "copy_settings": dict(settings_row) if settings_row is not None else None,
            "agent_validation": dict(validation_row) if validation_row is not None else None,
        }
    finally:
        conn.close()


async def _clone_account_into_target(
    target_db: Database,
    src_db: Path,
    account_id: str,
) -> ProvisionOutcome:
    """Copy one REAL account row, encrypted credentials and policy without mutating src_db."""
    existing = await target_db.fetchone(
        "SELECT id, role, user_address, enabled FROM accounts WHERE id = ?",
        (account_id,),
    )
    if existing is not None:
        return ProvisionOutcome(
            account_id=account_id,
            role=str(existing["role"]),
            status="cloned_existing",
            user_masked=mask_address(str(existing["user_address"])),
            note=f"already present in target DB (from {src_db.name})",
        )

    snapshot = _read_source_account_readonly(src_db, account_id)
    acct = snapshot["account"]
    role = str(acct["role"])
    label = str(acct["label"])
    user_address = str(acct["user_address"])
    execution_mode = str(acct.get("execution_mode") or "REAL")

    await AccountRepo(target_db).upsert(
        account_id,
        role,
        label,
        user_address,
        execution_mode=execution_mode,
    )
    await target_db.execute_write(
        "UPDATE accounts SET enabled = ?, identity_source = ?, builder_address = ?, "
        "builder_name = ?, builder_max_fee_rate = ?, builder_agent_expires_at_ms = ?, "
        "builder_verified_at = ?, builder_fee_policy = ? WHERE id = ?",
        (
            int(acct.get("enabled", 1)),
            str(acct.get("identity_source") or "direct"),
            acct.get("builder_address"),
            acct.get("builder_name"),
            acct.get("builder_max_fee_rate"),
            acct.get("builder_agent_expires_at_ms"),
            acct.get("builder_verified_at"),
            acct.get("builder_fee_policy"),
            account_id,
        ),
    )
    # Preserve algo verbatim so both AESGCM-v1 and SEC-08 AESGCM-v2 blobs decrypt cleanly.
    cred = snapshot["credential"]
    await target_db.execute_write(
        "INSERT INTO credentials(account_id, encrypted, algo, updated_at) "
        "VALUES (?, ?, ?, ?) "
        "ON CONFLICT(account_id) DO UPDATE SET "
        "encrypted=excluded.encrypted, algo=excluded.algo, updated_at=excluded.updated_at",
        (account_id, cred["encrypted"], cred["algo"], cred["updated_at"]),
    )

    raw_settings = snapshot["copy_settings"]
    if raw_settings is not None:
        policy = RiskPolicy(
            risk_percent=Decimal(str(raw_settings["risk_percent"])),
            max_leverage=int(raw_settings["max_leverage"]),
            max_entry_deviation_pct=Decimal(str(raw_settings["max_entry_deviation_pct"])),
            enabled=bool(raw_settings.get("enabled", 1)),
            allow_new_entries=bool(raw_settings.get("allow_new_entries", 1)),
        )
        await SettingsRepo(target_db).upsert_policy(
            policy,
            account_id,
            risk_base=str(raw_settings.get("risk_base") or "available_balance"),
        )

    raw_validation = snapshot.get("agent_validation")
    if raw_validation is not None:
        await AgentValidationRepo(target_db).upsert(account_id, raw_validation)

    return ProvisionOutcome(
        account_id=account_id,
        role=role,
        status="cloned",
        user_masked=mask_address(user_address),
        note=f"cloned read-only from {src_db.name}",
    )


def _generate_wallet_pair() -> tuple[str, str, str, str]:
    """Generate fresh (main_address, main_key, signer_address, signer_key)."""
    main = Account.create()
    signer = Account.create()
    main_key = main.key.hex()
    signer_key = signer.key.hex()
    return (
        main.address,
        main_key if main_key.startswith("0x") else f"0x{main_key}",
        signer.address,
        signer_key if signer_key.startswith("0x") else f"0x{signer_key}",
    )


async def _approve_agent_with_retry(
    http: httpx.AsyncClient,
    base_url: str,
    limiter: RateLimits,
    *,
    user_address: str,
    signer_address: str,
    main_key: str,
    agent_name: str,
    expired_ms: int,
    cfg: Settings,
) -> None:
    """Step 1: register combined ApproveAgent (+Builder) with bounded retry."""
    last_exc: Exception | None = None
    for attempt in range(4):
        params = build_approve_agent_params(
            user_address=user_address,
            signer_address=signer_address,
            agent_name=agent_name,
            expired_ms=expired_ms,
            nonce=next_nonce(),
            builder_address=cfg.builder_address,
            max_fee_rate=cfg.max_fee_rate,
            builder_name=cfg.builder_name,
            aster_chain="Testnet",
        )
        submitted = sign_approve_agent_submission(
            params, main_key, chain_id=cfg.registration_chain_id
        )
        try:
            await post_signed_registration(
                http,
                base_url,
                limiter,
                "/fapi/v3/approveAgent",
                submitted,
                weight=50,
            )
            return
        except ManagementError as exc:
            last_exc = exc
            if not exc.outcome_unknown and exc.code not in {429, -1003, -1000, -1006, -1007}:
                raise
            await asyncio.sleep(1.0 * (attempt + 1) + random.uniform(0.1, 0.4))
    detail = sanitize_error_message(last_exc) if last_exc is not None else "unknown error"
    raise RuntimeError(f"approveAgent failed after retries: {detail}")


async def _claim_faucet_with_retry(
    http: httpx.AsyncClient,
    *,
    main_address: str,
    main_key: str,
) -> dict[str, Any]:
    """Steps 2 & 3: probe faucet/info then submit EIP-712 ClaimTestnetToken."""
    last_error = "unknown faucet failure"
    for attempt in range(4):
        try:
            info_resp = await http.get(
                f"{FAUCET_BASE_URL}{FAUCET_INFO_PATH}",
                params={"address": main_address},
                headers=FAUCET_HEADERS,
            )
            if info_resp.status_code >= 500 or info_resp.status_code == 429:
                last_error = f"faucet/info HTTP {info_resp.status_code}"
                await asyncio.sleep(1.5 * (attempt + 1) + random.uniform(0.2, 0.6))
                continue
            info_body = info_resp.json()
            if str(info_body.get("code")) == "099050":
                last_error = "faucet/info returned 099050 (account propagation lag)"
                await asyncio.sleep(2.0 * (attempt + 1) + random.uniform(0.2, 0.6))
                continue

            nonce_ms = int(time.time() * 1000)
            claim_payload = sign_faucet_claim_payload(main_address, main_key, nonce_ms)
            claim_resp = await http.post(
                f"{FAUCET_BASE_URL}{FAUCET_CLAIM_PATH}",
                json=claim_payload,
                headers={**FAUCET_HEADERS, "Content-Type": "application/json"},
            )
            if claim_resp.status_code >= 500 or claim_resp.status_code == 429:
                last_error = f"faucet/claim HTTP {claim_resp.status_code}"
                await asyncio.sleep(2.0 * (attempt + 1) + random.uniform(0.2, 0.6))
                continue
            claim_body = claim_resp.json()
            code = str(claim_body.get("code", ""))
            if claim_body.get("success") is True or code in {"000000", "0"}:
                return {"claimed": True, "code": code}
            # Already-claimed responses are safe to treat as funded on resume.
            msg = str(claim_body.get("message") or claim_body.get("msg") or "")
            if "already" in msg.lower() or "claimed" in msg.lower():
                return {"claimed": False, "code": code, "already_claimed": True}
            last_error = f"faucet/claim code={code!r} msg={sanitize_error_text(msg, max_len=120)!r}"
        except (httpx.HTTPError, ValueError) as exc:
            last_error = sanitize_error_message(exc)
        await asyncio.sleep(2.0 * (attempt + 1) + random.uniform(0.2, 0.6))
    raise RuntimeError(f"faucet claim failed after retries: {last_error}")


async def _read_balances(client: AsterClient, account_id: str) -> tuple[Decimal, Decimal]:
    balances = await client.balance(account_id)
    usdt = Decimal(0)
    aster = Decimal(0)
    for item in balances:
        asset = item.asset.upper()
        if asset == "USDT":
            usdt = item.available_balance
        elif asset == "ASTER":
            aster = item.available_balance
    return usdt, aster


async def _wait_for_faucet_credit(
    client: AsterClient,
    account_id: str,
    *,
    timeout_s: float = 20.0,
) -> tuple[Decimal, Decimal]:
    deadline = time.monotonic() + timeout_s
    usdt = aster = Decimal(0)
    while time.monotonic() < deadline:
        usdt, aster = await _read_balances(client, account_id)
        if usdt >= MIN_FUNDED_USDT:
            return usdt, aster
        await asyncio.sleep(1.5)
    return usdt, aster


async def _verify_and_normalize(
    client: AsterClient,
    account_id: str,
    *,
    want_dual: bool,
    expected_builder: str,
) -> dict[str, Any]:
    """Step 4: signed /agent + /builder + /balance + /positionSide/dual normalization."""
    agent_dto = await client.agent(account_id)
    if (
        agent_dto.can_read is not True
        or agent_dto.can_perp_trade is not True
        or agent_dto.can_withdraw is not False
    ):
        raise RuntimeError(
            f"unexpected agent permissions for {account_id}: "
            f"can_read={agent_dto.can_read}, can_perp_trade={agent_dto.can_perp_trade}, "
            f"can_withdraw={agent_dto.can_withdraw}"
        )

    builder_verified = False
    if expected_builder:
        builders = await client.builder(account_id)
        builder_verified = any(
            (b.builder_address or "").strip().lower() == expected_builder.lower() for b in builders
        )
        if not builder_verified:
            raise RuntimeError(f"builder {mask_address(expected_builder)} not confirmed on Aster")

    usdt, aster = await _read_balances(client, account_id)
    current_dual = await client.get_position_mode(account_id)
    if current_dual != want_dual:
        await client.set_position_mode(account_id, want_dual)
        current_dual = await client.get_position_mode(account_id)
    multi_assets = await client.get_multi_assets_mode(account_id)

    return {
        "usdt": usdt,
        "aster": aster,
        "builder_verified": builder_verified,
        "position_mode": "HEDGE" if current_dual else "ONE_WAY",
        "multi_assets": multi_assets,
        "agent_expires_at_ms": agent_dto.expired,
        "agent_dto": agent_dto,
    }


def _build_agent_validation(
    agent_dto: Any,
    *,
    signer_address: str,
    default_expiry_ms: int,
    checked_at: str,
) -> AgentValidation:
    ip_whitelist = getattr(agent_dto, "ip_whitelist", None)
    if isinstance(ip_whitelist, list):
        whitelist_text = ",".join(str(item).strip() for item in ip_whitelist if str(item).strip())
    else:
        whitelist_text = str(ip_whitelist or "")
    expired_raw = getattr(agent_dto, "expired", None)
    expired_ms = int(expired_raw) if expired_raw else default_expiry_ms
    resolved_signer = str(getattr(agent_dto, "agent_address", None) or signer_address)
    return AgentValidation(
        signer_address=resolved_signer,
        can_read=bool(getattr(agent_dto, "can_read", True)),
        can_perp_trade=bool(getattr(agent_dto, "can_perp_trade", True)),
        can_withdraw=bool(getattr(agent_dto, "can_withdraw", False)),
        expired_ms=expired_ms,
        ip_whitelist=whitelist_text,
        status="VALID",
        checked_at=checked_at,
        last_error_code=None,
    )


async def _provision_one_follower(
    *,
    account_id: str,
    cfg: Settings,
    db: Database,
    creds: SqliteCredentials,
    client: AsterClient,
    http: httpx.AsyncClient,
    limiter: RateLimits,
    want_dual: bool,
    start_paused: bool,
    semaphore: asyncio.Semaphore,
    max_entry_deviation_pct: Decimal = DEFAULT_MAX_ENTRY_DEVIATION_PCT,
) -> ProvisionOutcome:
    async with semaphore:
        await asyncio.sleep(random.uniform(0.15, 0.55))
        existing = await db.fetchone(
            "SELECT id, user_address, enabled FROM accounts WHERE id = ?",
            (account_id,),
        )
        now_ms = int(time.time() * 1000)
        default_expiry_ms = now_ms + DEFAULT_AGENT_EXPIRY_DAYS * 86_400_000

        if existing is not None:
            identity = creds.identity(account_id)
            main_key = creds.main_private_key(account_id)
            # Check whether account is already approved + funded on Aster.
            try:
                verified = await _verify_and_normalize(
                    client,
                    account_id,
                    want_dual=want_dual,
                    expected_builder=cfg.builder_address,
                )
                if verified["usdt"] >= MIN_FUNDED_USDT:
                    verified_at = datetime.now(UTC).isoformat()
                    await AgentValidationRepo(db).upsert(
                        account_id,
                        _build_agent_validation(
                            verified["agent_dto"],
                            signer_address=identity.signer,
                            default_expiry_ms=default_expiry_ms,
                            checked_at=verified_at,
                        ),
                    )
                    return ProvisionOutcome(
                        account_id=account_id,
                        role="follower",
                        status="resumed_ready",
                        user_masked=mask_address(identity.user),
                        signer_masked=mask_address(identity.signer),
                        usdt_balance=str(verified["usdt"]),
                        aster_balance=str(verified["aster"]),
                        builder_verified=bool(verified["builder_verified"]),
                        position_mode=str(verified["position_mode"]),
                        multi_assets=bool(verified["multi_assets"]),
                    )
            except AsterError:
                if main_key is None:
                    raise
                await _approve_agent_with_retry(
                    http,
                    cfg.rest_base_url,
                    limiter,
                    user_address=identity.user,
                    signer_address=identity.signer,
                    main_key=main_key,
                    agent_name=f"ct-{account_id}"[:24],
                    expired_ms=default_expiry_ms,
                    cfg=cfg,
                )
            if main_key is None:
                raise RuntimeError(f"cannot resume faucet claim for {account_id}: no main key")
            await _claim_faucet_with_retry(http, main_address=identity.user, main_key=main_key)
            await _wait_for_faucet_credit(client, account_id)
            verified = await _verify_and_normalize(
                client,
                account_id,
                want_dual=want_dual,
                expected_builder=cfg.builder_address,
            )
            status = "resumed_funded"
        else:
            main_addr, main_key, signer_addr, signer_key = _generate_wallet_pair()
            # Step 1: ApproveAgent (+Builder) FIRST before faucet.
            await _approve_agent_with_retry(
                http,
                cfg.rest_base_url,
                limiter,
                user_address=main_addr,
                signer_address=signer_addr,
                main_key=main_key,
                agent_name=f"ct-{account_id}"[:24],
                expired_ms=default_expiry_ms,
                cfg=cfg,
            )
            # Persist encrypted credentials immediately so crashes mid-faucet are resumable.
            await creds.import_identity(
                account_id=account_id,
                user=main_addr,
                signer_private_key_hex=signer_key,
                role="follower",
                label=account_id,
                main_private_key_hex=main_key,
            )
            identity = creds.identity(account_id)
            # Steps 2 & 3: Faucet info + ClaimTestnetToken.
            await _claim_faucet_with_retry(http, main_address=main_addr, main_key=main_key)
            await _wait_for_faucet_credit(client, account_id)
            # Step 4: Signed verification + position mode normalization.
            verified = await _verify_and_normalize(
                client,
                account_id,
                want_dual=want_dual,
                expected_builder=cfg.builder_address,
            )
            status = "provisioned"

        verified_at = datetime.now(UTC).isoformat()
        await db.execute_write(
            "UPDATE accounts SET enabled = 1, identity_source = ?, builder_address = ?, "
            "builder_name = ?, builder_max_fee_rate = ?, builder_agent_expires_at_ms = ?, "
            "builder_verified_at = ? WHERE id = ?",
            (
                "builder" if cfg.builder_address else "direct",
                cfg.builder_address or None,
                cfg.builder_name if cfg.builder_address else None,
                cfg.max_fee_rate if cfg.builder_address else None,
                verified["agent_expires_at_ms"] or default_expiry_ms,
                verified_at if verified["builder_verified"] else None,
                account_id,
            ),
        )
        await AgentValidationRepo(db).upsert(
            account_id,
            _build_agent_validation(
                verified["agent_dto"],
                signer_address=identity.signer,
                default_expiry_ms=default_expiry_ms,
                checked_at=verified_at,
            ),
        )
        await SettingsRepo(db).upsert_policy(
            RiskPolicy(
                risk_percent=Decimal("0.01"),
                max_leverage=20,
                max_entry_deviation_pct=max_entry_deviation_pct,
                enabled=True,
                allow_new_entries=not start_paused,
            ),
            account_id,
        )
        return ProvisionOutcome(
            account_id=account_id,
            role="follower",
            status=status,
            user_masked=mask_address(identity.user),
            signer_masked=mask_address(identity.signer),
            usdt_balance=str(verified["usdt"]),
            aster_balance=str(verified["aster"]),
            builder_verified=bool(verified["builder_verified"]),
            position_mode=str(verified["position_mode"]),
            multi_assets=bool(verified["multi_assets"]),
        )


def _parser() -> argparse.ArgumentParser:
    today = datetime.now(UTC).strftime("%Y%m%d")
    parser = argparse.ArgumentParser(
        description=(
            "Provision an isolated 0600 Aster Testnet SQLite database with cloned "
            "accounts plus N newly generated faucet-funded real follower wallets."
        )
    )
    parser.add_argument(
        "--db",
        type=Path,
        default=Path("data") / f"scale-30real-{today}.sqlite3",
        help="Target isolated SQLite database path (created 0600; resumable).",
    )
    parser.add_argument(
        "--count",
        type=int,
        default=DEFAULT_COUNT,
        help=(
            f"Number of fresh testnet follower wallets to provision "
            f"(0..{MAX_COUNT}, default {DEFAULT_COUNT})."
        ),
    )
    parser.add_argument(
        "--prefix",
        type=str,
        default="scale-f",
        help="Account ID prefix for newly provisioned followers (default: scale-f).",
    )
    parser.add_argument(
        "--concurrency",
        type=int,
        default=DEFAULT_CONCURRENCY,
        help=(
            f"Concurrent wallet provisioning workers "
            f"(1..{MAX_CONCURRENCY}, default {DEFAULT_CONCURRENCY})."
        ),
    )
    parser.add_argument(
        "--position-mode",
        choices=("one_way", "hedge"),
        default=None,
        help=(
            "Target futures position mode to normalize on each wallet "
            "(defaults to Settings().position_mode)."
        ),
    )
    parser.add_argument(
        "--clone-account",
        action="append",
        default=[],
        metavar="SRC_DB:ACCOUNT_ID",
        help=(
            "Repeatable read-only clone of an existing REAL account "
            "(e.g. data/copytrade.sqlite3:main)."
        ),
    )
    parser.add_argument(
        "--bind-telegram-user",
        type=int,
        default=None,
        metavar="TELEGRAM_USER_ID",
        help="Optional Telegram user ID to bind to one provisioned scale follower for Mini App QA.",
    )
    parser.add_argument(
        "--bind-chat-id",
        type=int,
        default=None,
        help="Optional chat ID for --bind-telegram-user (defaults to --bind-telegram-user).",
    )
    parser.add_argument(
        "--bind-account",
        type=str,
        default=None,
        help="Account ID to bind when --bind-telegram-user is set (default: first scale follower).",
    )
    parser.add_argument(
        "--paused",
        action="store_true",
        help="Seed newly provisioned followers with allow_new_entries=False.",
    )
    parser.add_argument(
        "--max-entry-deviation-pct",
        type=Decimal,
        default=DEFAULT_MAX_ENTRY_DEVIATION_PCT,
        help=(
            "Max entry deviation fraction for newly provisioned followers "
            f"(0 < val < 1, default {DEFAULT_MAX_ENTRY_DEVIATION_PCT})."
        ),
    )
    parser.add_argument(
        "--report",
        type=Path,
        default=None,
        help="Optional path to write the secret-safe JSON summary report.",
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help=(
            "Validate testnet guard, clone specs and provisioning plan "
            "without network or DB writes."
        ),
    )
    return parser


async def run(args: argparse.Namespace) -> dict[str, Any]:
    cfg = ensure_testnet_settings(Settings())
    if args.concurrency < 1 or args.concurrency > MAX_CONCURRENCY:
        raise ValueError(f"--concurrency must be in 1..{MAX_CONCURRENCY}, got {args.concurrency}")
    max_entry_deviation_pct = Decimal(str(args.max_entry_deviation_pct))
    if not (Decimal(0) < max_entry_deviation_pct < Decimal(1)):
        raise ValueError(
            f"--max-entry-deviation-pct must be in (0, 1), got {max_entry_deviation_pct}"
        )
    scale_ids = plan_scale_account_ids(args.count, args.prefix)
    clone_specs = [parse_clone_spec(spec) for spec in args.clone_account]
    effective_position_mode = (args.position_mode or cfg.position_mode).upper()
    bind_target = args.bind_account or (scale_ids[0] if scale_ids else None)
    if args.bind_telegram_user is not None and not bind_target:
        raise ValueError("--bind-telegram-user requires --bind-account or --count >= 1")

    if args.dry_run:
        clone_preview = []
        for src_db, account_id in clone_specs:
            snap = _read_source_account_readonly(src_db, account_id)
            clone_preview.append(
                {
                    "src_db": str(src_db),
                    "account_id": account_id,
                    "role": str(snap["account"]["role"]),
                    "user_masked": mask_address(str(snap["account"]["user_address"])),
                }
            )
        return {
            "dry_run": True,
            "target_db": str(args.db),
            "rest_base_url": cfg.rest_base_url,
            "builder_masked": mask_address(cfg.builder_address) if cfg.builder_address else None,
            "max_fee_rate": cfg.max_fee_rate if cfg.builder_address else None,
            "position_mode": effective_position_mode,
            "max_entry_deviation_pct": str(max_entry_deviation_pct),
            "concurrency": args.concurrency,
            "clones": clone_preview,
            "planned_followers": scale_ids,
            "bind_telegram_user": args.bind_telegram_user,
            "bind_account": bind_target if args.bind_telegram_user is not None else None,
        }

    _prepare_private_db_path(args.db)
    db = Database(args.db)
    await db.connect()
    await db.migrate()
    _chmod_db_private(args.db)

    outcomes: list[ProvisionOutcome] = []
    errors: list[dict[str, str]] = []
    want_dual = effective_position_mode == "HEDGE"

    try:
        for src_db, account_id in clone_specs:
            outcomes.append(await _clone_account_into_target(db, src_db, account_id))

        creds = SqliteCredentials(
            db, cfg.encryption_key_bytes(), trading_chain_id=cfg.trading_chain_id
        )
        await creds.load()
        limiter = RateLimits(
            cfg.weight_limit_per_min,
            cfg.orders_limit_per_min,
            cfg.orders_limit_per_10s,
        )
        nonce_store = NonceStore(db)
        semaphore = asyncio.Semaphore(args.concurrency)

        async with httpx.AsyncClient(timeout=httpx.Timeout(25.0)) as http:
            client = AsterClient(
                http,
                cfg.rest_base_url,
                limiter,
                creds,
                creds,
                nonce_store,
            )

            async def _worker(account_id: str) -> None:
                try:
                    outcome = await _provision_one_follower(
                        account_id=account_id,
                        cfg=cfg,
                        db=db,
                        creds=creds,
                        client=client,
                        http=http,
                        limiter=limiter,
                        want_dual=want_dual,
                        start_paused=args.paused,
                        semaphore=semaphore,
                        max_entry_deviation_pct=max_entry_deviation_pct,
                    )
                    outcomes.append(outcome)
                except Exception as exc:  # noqa: BLE001 - collect per-wallet errors for resumability
                    errors.append({"account_id": account_id, "error": sanitize_error_message(exc)})

            await asyncio.gather(*(_worker(aid) for aid in scale_ids))

        if args.bind_telegram_user is not None and bind_target is not None:
            exists = await db.fetchone("SELECT id FROM accounts WHERE id = ?", (bind_target,))
            if exists is None:
                errors.append(
                    {
                        "account_id": bind_target,
                        "error": (
                            "cannot bind telegram user: target account missing after provisioning"
                        ),
                    }
                )
            else:
                chat_id = args.bind_chat_id or args.bind_telegram_user
                await TelegramUserRepo(db).upsert(
                    args.bind_telegram_user,
                    chat_id,
                    role="USER",
                    account_id=bind_target,
                )
                for item in outcomes:
                    if item.account_id == bind_target:
                        item.telegram_user_id = args.bind_telegram_user
    finally:
        await db.close()
        _chmod_db_private(args.db)

    summary = {
        "dry_run": False,
        "generated_at": datetime.now(UTC).isoformat(),
        "target_db": str(args.db),
        "db_mode_octal": oct(args.db.stat().st_mode & 0o777),
        "rest_base_url": cfg.rest_base_url,
        "builder_masked": mask_address(cfg.builder_address) if cfg.builder_address else None,
        "max_fee_rate": cfg.max_fee_rate if cfg.builder_address else None,
        "position_mode": effective_position_mode,
        "max_entry_deviation_pct": str(max_entry_deviation_pct),
        "total_outcomes": len(outcomes),
        "error_count": len(errors),
        "outcomes": [asdict(item) for item in sorted(outcomes, key=lambda o: o.account_id)],
        "errors": errors,
    }
    if args.report is not None:
        _write_private_json(args.report, summary)
    return summary


async def _main() -> int:
    args = _parser().parse_args()
    summary = await run(args)
    print(json.dumps(summary, indent=2, sort_keys=True))
    return 1 if summary.get("error_count", 0) else 0


if __name__ == "__main__":
    raise SystemExit(asyncio.run(_main()))
