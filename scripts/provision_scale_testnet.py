from __future__ import annotations

import argparse
import asyncio
import json
import random
import sys
import time
from dataclasses import asdict, dataclass
from datetime import UTC, datetime
from decimal import Decimal
from pathlib import Path
from typing import Any

_SCRIPTS = Path(__file__).resolve().parent
if str(_SCRIPTS) not in sys.path:
    sys.path.insert(0, str(_SCRIPTS))

import _common as _cm  # noqa: E402
import _faucet_eip712 as _fe  # noqa: E402
import httpx  # noqa: E402

from copytradeaster.aster.rate_limits import RateLimits  # noqa: E402
from copytradeaster.aster.trading_api import AsterClient, AsterError  # noqa: E402
from copytradeaster.config import Settings  # noqa: E402
from copytradeaster.credentials.service import SqliteCredentials  # noqa: E402
from copytradeaster.domain.models import RiskPolicy  # noqa: E402
from copytradeaster.storage.database import Database  # noqa: E402
from copytradeaster.storage.repositories import (  # noqa: E402
    AgentValidationRepo,
    NonceStore,
    SettingsRepo,
    TelegramUserRepo,
)

MAX_COUNT, MAX_CONCURRENCY = 35, 5
DEFAULT_AGENT_EXPIRY_DAYS = 180
DEFAULT_MAX_ENTRY_DEVIATION_PCT = Decimal("0.05")
_approve_agent_with_retry = _fe.approve_agent_with_retry
_claim_faucet_with_retry = _fe.claim_faucet_with_retry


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


def parse_clone_spec(raw: str) -> tuple[Path, str]:
    db_part, sep, aid = raw.strip().rpartition(":")
    if not sep or not db_part.strip() or not aid.strip():
        raise ValueError(f"invalid --clone-account spec {raw!r}; expected <src_db>:<account_id>")
    return Path(db_part.strip()), aid.strip()


def plan_scale_account_ids(count: int, prefix: str = "scale-f") -> list[str]:
    if not (0 <= count <= MAX_COUNT):
        raise ValueError(f"--count must be in 0..{MAX_COUNT}, got {count}")
    if not (cleaned := prefix.strip()):
        raise ValueError("--prefix must be non-empty")
    return [f"{cleaned}{i:02d}" for i in range(1, count + 1)]


async def _clone_account_into_target(
    target_db: Database, src_db: Path, aid: str
) -> ProvisionOutcome:
    row = await target_db.fetchone("SELECT role, user_address FROM accounts WHERE id = ?", (aid,))
    if row is not None:
        note = f"already present in target DB (from {src_db.name})"
        return ProvisionOutcome(
            aid,
            str(row["role"]),
            "cloned_existing",
            _cm.mask_address(str(row["user_address"])),
            note=note,
        )
    snap = _cm.read_source_account_readonly(src_db, aid)
    await _cm.clone_account_snapshot(target_db, aid, snap)
    acct = snap["account"]
    return ProvisionOutcome(
        aid,
        str(acct["role"]),
        "cloned",
        _cm.mask_address(str(acct["user_address"])),
        note=f"cloned read-only from {src_db.name}",
    )


def _outcome(aid: str, status: str, ident: Any, v: dict[str, Any]) -> ProvisionOutcome:
    return ProvisionOutcome(
        aid,
        "follower",
        status,
        _cm.mask_address(ident.user),
        _cm.mask_address(ident.signer),
        str(v["usdt"]),
        str(v["aster"]),
        bool(v["builder_verified"]),
        str(v["position_mode"]),
        bool(v["multi_assets"]),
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
        existing = await db.fetchone("SELECT id FROM accounts WHERE id = ?", (account_id,))
        exp_ms = int(time.time() * 1000) + DEFAULT_AGENT_EXPIRY_DAYS * 86_400_000

        async def approve(user: str, signer: str, mkey: str) -> None:
            await _approve_agent_with_retry(
                http,
                cfg.rest_base_url,
                limiter,
                user_address=user,
                signer_address=signer,
                main_key=mkey,
                agent_name=f"ct-{account_id}"[:24],
                expired_ms=exp_ms,
                cfg=cfg,
            )

        async def save_val(v: dict[str, Any], signer: str, ts: str) -> None:
            val = _fe.build_agent_validation(v["agent_dto"], signer, exp_ms, ts)
            await AgentValidationRepo(db).upsert(account_id, val)

        if existing is not None:
            ident, main_key = creds.identity(account_id), creds.main_private_key(account_id)
            try:
                v = await _fe.verify_and_normalize(
                    client, account_id, want_dual, cfg.builder_address
                )
                if v["usdt"] >= _fe.MIN_FUNDED_USDT:
                    await save_val(v, ident.signer, datetime.now(UTC).isoformat())
                    return _outcome(account_id, "resumed_ready", ident, v)
            except AsterError:
                if main_key is None:
                    raise
                await approve(ident.user, ident.signer, main_key)
            if main_key is None:
                raise RuntimeError(f"cannot resume faucet claim for {account_id}: no main key")
            status = "resumed_funded"
        else:
            m_addr, main_key, s_addr, s_key = _fe.generate_wallet_pair()
            await approve(m_addr, s_addr, main_key)
            await creds.import_identity(
                account_id=account_id,
                user=m_addr,
                signer_private_key_hex=s_key,
                role="follower",
                label=account_id,
                main_private_key_hex=main_key,
            )
            ident, status = creds.identity(account_id), "provisioned"

        await _claim_faucet_with_retry(http, main_address=ident.user, main_key=main_key)
        await _fe.wait_for_faucet_credit(client, account_id)
        v = await _fe.verify_and_normalize(client, account_id, want_dual, cfg.builder_address)
        now, has_b = datetime.now(UTC).isoformat(), bool(cfg.builder_address)
        vals = (
            "builder" if has_b else "direct",
            cfg.builder_address or None,
            cfg.builder_name if has_b else None,
            cfg.max_fee_rate if has_b else None,
            v["agent_expires_at_ms"] or exp_ms,
            now if v["builder_verified"] else None,
            account_id,
        )
        await db.execute_write(
            "UPDATE accounts SET enabled=1, identity_source=?, builder_address=?, "
            "builder_name=?, builder_max_fee_rate=?, builder_agent_expires_at_ms=?, "
            "builder_verified_at=? WHERE id=?",
            vals,
        )
        await save_val(v, ident.signer, now)
        policy = RiskPolicy(
            risk_percent=Decimal("0.01"),
            max_leverage=20,
            max_entry_deviation_pct=max_entry_deviation_pct,
            enabled=True,
            allow_new_entries=not start_paused,
        )
        await SettingsRepo(db).upsert_policy(policy, account_id)
        return _outcome(account_id, status, ident, v)


def _parser() -> argparse.ArgumentParser:
    today = datetime.now(UTC).strftime("%Y%m%d")
    p = argparse.ArgumentParser(description="Provision an isolated 0600 Aster Testnet scale DB.")
    p.add_argument("--db", type=Path, default=Path("data") / f"scale-30real-{today}.sqlite3")
    p.add_argument("--count", type=int, default=28)
    p.add_argument("--prefix", default="scale-f")
    p.add_argument("--concurrency", type=int, default=3)
    p.add_argument("--position-mode", choices=("one_way", "hedge"), default=None)
    p.add_argument("--clone-account", action="append", default=[], metavar="SRC_DB:ACCOUNT_ID")
    p.add_argument("--bind-telegram-user", type=int, default=None, metavar="TELEGRAM_USER_ID")
    p.add_argument("--bind-chat-id", type=int, default=None)
    p.add_argument("--bind-account", default=None)
    p.add_argument("--paused", action="store_true")
    p.add_argument(
        "--max-entry-deviation-pct", type=Decimal, default=DEFAULT_MAX_ENTRY_DEVIATION_PCT
    )
    p.add_argument("--report", type=Path, default=None)
    p.add_argument("--dry-run", action="store_true")
    return p


async def run(args: argparse.Namespace) -> dict[str, Any]:
    cfg = _cm.require_testnet(
        Settings(), "provision_scale_testnet.py", check_ws=True, use_system_exit=True
    )
    if not (1 <= args.concurrency <= MAX_CONCURRENCY):
        raise ValueError(f"--concurrency must be in 1..{MAX_CONCURRENCY}, got {args.concurrency}")
    max_dev = Decimal(str(args.max_entry_deviation_pct))
    if not (Decimal(0) < max_dev < Decimal(1)):
        raise ValueError(f"--max-entry-deviation-pct must be in (0, 1), got {max_dev}")
    scale_ids = plan_scale_account_ids(args.count, args.prefix)
    clone_specs = [parse_clone_spec(s) for s in args.clone_account]
    pos_mode = (args.position_mode or cfg.position_mode).upper()
    bind_target = args.bind_account or (scale_ids[0] if scale_ids else None)
    if args.bind_telegram_user is not None and not bind_target:
        raise ValueError("--bind-telegram-user requires --bind-account or --count >= 1")

    base = {
        "target_db": str(args.db),
        "rest_base_url": cfg.rest_base_url,
        "builder_masked": _cm.mask_address(cfg.builder_address) if cfg.builder_address else None,
        "max_fee_rate": cfg.max_fee_rate if cfg.builder_address else None,
        "position_mode": pos_mode,
        "max_entry_deviation_pct": str(max_dev),
    }
    if args.dry_run:
        clones = []
        for s, a in clone_specs:
            acct = _cm.read_source_account_readonly(s, a)["account"]
            clones.append(
                {
                    "src_db": str(s),
                    "account_id": a,
                    "role": str(acct["role"]),
                    "user_masked": _cm.mask_address(str(acct["user_address"])),
                }
            )
        return {
            **base,
            "dry_run": True,
            "concurrency": args.concurrency,
            "clones": clones,
            "planned_followers": scale_ids,
            "bind_telegram_user": args.bind_telegram_user,
            "bind_account": bind_target if args.bind_telegram_user is not None else None,
        }

    _cm.prepare_private_db_path(args.db)
    db = Database(args.db)
    await db.connect()
    await db.migrate()
    _cm.chmod_db_private(args.db)
    outcomes, errors = [], []
    try:
        for src_db, aid in clone_specs:
            outcomes.append(await _clone_account_into_target(db, src_db, aid))
        creds = SqliteCredentials(
            db, cfg.encryption_key_bytes(), trading_chain_id=cfg.trading_chain_id
        )
        await creds.load()
        lim = RateLimits(
            cfg.weight_limit_per_min, cfg.orders_limit_per_min, cfg.orders_limit_per_10s
        )
        sem = asyncio.Semaphore(args.concurrency)
        async with httpx.AsyncClient(timeout=httpx.Timeout(25.0)) as http:
            client = AsterClient(http, cfg.rest_base_url, lim, creds, creds, NonceStore(db))

            async def _worker(aid: str) -> None:
                try:
                    res = await _provision_one_follower(
                        account_id=aid,
                        cfg=cfg,
                        db=db,
                        creds=creds,
                        client=client,
                        http=http,
                        limiter=lim,
                        want_dual=pos_mode == "HEDGE",
                        start_paused=args.paused,
                        semaphore=sem,
                        max_entry_deviation_pct=max_dev,
                    )
                    outcomes.append(res)
                except Exception as exc:
                    errors.append({"account_id": aid, "error": _cm.sanitize_error_message(exc)})

            await asyncio.gather(*(_worker(aid) for aid in scale_ids))

        if args.bind_telegram_user is not None and bind_target is not None:
            if await db.fetchone("SELECT id FROM accounts WHERE id = ?", (bind_target,)) is None:
                errors.append(
                    {
                        "account_id": bind_target,
                        "error": "cannot bind telegram user: target account missing",
                    }
                )
            else:
                chat = args.bind_chat_id or args.bind_telegram_user
                await TelegramUserRepo(db).upsert(
                    args.bind_telegram_user, chat, role="USER", account_id=bind_target
                )
                for item in outcomes:
                    if item.account_id == bind_target:
                        item.telegram_user_id = args.bind_telegram_user
    finally:
        await db.close()
        _cm.chmod_db_private(args.db)

    summary = {
        **base,
        "dry_run": False,
        "generated_at": datetime.now(UTC).isoformat(),
        "db_mode_octal": oct(args.db.stat().st_mode & 0o777),
        "total_outcomes": len(outcomes),
        "error_count": len(errors),
        "outcomes": [asdict(o) for o in sorted(outcomes, key=lambda x: x.account_id)],
        "errors": errors,
    }
    if args.report is not None:
        _cm.write_private_json(args.report, summary)
    return summary


async def _main() -> int:
    summary = await run(_parser().parse_args())
    print(json.dumps(summary, indent=2, sort_keys=True))
    return 1 if summary.get("error_count", 0) else 0


if __name__ == "__main__":
    raise SystemExit(asyncio.run(_main()))
