from __future__ import annotations

import contextlib
import json
import os
import re
import sqlite3
import sys
from collections.abc import AsyncIterator, Iterator
from datetime import UTC, datetime
from decimal import ROUND_CEILING, ROUND_FLOOR, Decimal
from pathlib import Path
from typing import Any

_SRC = Path(__file__).resolve().parents[1] / "src"
if str(_SRC) not in sys.path:
    sys.path.insert(0, str(_SRC))

import httpx  # noqa: E402

from copytradeaster.aster.management_api import ManagementError  # noqa: E402
from copytradeaster.aster.rate_limits import RateLimits  # noqa: E402
from copytradeaster.aster.trading_api import (  # noqa: E402
    AsterClient,
    AsterError,
    PlaceOrderRequest,
)
from copytradeaster.config import Settings  # noqa: E402
from copytradeaster.credentials.service import SqliteCredentials  # noqa: E402
from copytradeaster.domain.models import PosSide, RiskPolicy, Side  # noqa: E402
from copytradeaster.storage.database import Database  # noqa: E402
from copytradeaster.storage.repositories import (  # noqa: E402
    AccountRepo,
    AgentValidationRepo,
    NonceStore,
    SettingsRepo,
)

_SENSITIVE = r"signature|initdata|private_key|main_key|signer_key|ticket|listenkey"
_REDACT_RES = (
    (re.compile(r"\?[^\s\"'<>]+"), "?<redacted>"),
    (re.compile(rf"(?i)\b({_SENSITIVE})=([^&\s\"',}}]+)"), r"\1=<redacted>"),
    (re.compile(r"bot\d+:[A-Za-z0-9_-]+"), "bot<redacted>"),
    (re.compile(r"(?:0x)?[0-9a-fA-F]{32,}"), "<hex>"),
)
_EXTRA_COLS = (
    "builder_address",
    "builder_name",
    "builder_max_fee_rate",
    "builder_agent_expires_at_ms",
    "builder_verified_at",
    "builder_fee_policy",
)


def _db_files(p: Path) -> tuple[Path, Path, Path]:
    return (p, p.with_name(f"{p.name}-wal"), p.with_name(f"{p.name}-shm"))


def chmod_db_private(db_path: Path) -> None:
    for p in _db_files(db_path):
        if p.exists():
            os.chmod(p, 0o600)


def prepare_private_db_path(db_path: Path, *, exclusive: bool = False) -> None:
    db_path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    if exclusive or not db_path.exists():
        os.close(os.open(db_path, os.O_CREAT | os.O_EXCL | os.O_RDWR, 0o600))
    chmod_db_private(db_path)


@contextlib.contextmanager
def _open_ro(src: Path) -> Iterator[sqlite3.Connection]:
    if not src.exists():
        raise FileNotFoundError(f"source database does not exist: {src}")
    no_wal = not src.with_name(f"{src.name}-wal").exists()
    imm = "&immutable=1" if not os.access(src.parent, os.W_OK) and no_wal else ""
    with contextlib.closing(sqlite3.connect(f"file:{src}?mode=ro{imm}", uri=True)) as conn:
        conn.row_factory = sqlite3.Row
        yield conn


def backup_sqlite(src: Path, dst: Path, *, private: bool = False) -> None:
    dst.parent.mkdir(mode=0o700 if private else 0o755, parents=True, exist_ok=True)
    if private:
        for p in _db_files(dst):
            if p.exists():
                p.unlink()
        prepare_private_db_path(dst, exclusive=True)
    with _open_ro(src) as origin, contextlib.closing(sqlite3.connect(dst)) as copy:
        origin.backup(copy)
    if private:
        chmod_db_private(dst)


def require_testnet(
    cfg: Settings, name: str, *, check_ws: bool = False, use_system_exit: bool = False
) -> Settings:
    bad_ws = check_ws and any(
        "testnet" not in u.lower() for u in (cfg.rest_base_url, cfg.ws_user_base)
    )
    if not cfg.is_testnet or cfg.allow_mainnet or bad_ws:
        msg = (
            f"REFUSED: {name} is testnet-only (rest={cfg.rest_base_url!r}, "
            f"ws={cfg.ws_user_base!r}, allow_mainnet={cfg.allow_mainnet!r})."
        )
        raise SystemExit(msg) if use_system_exit else RuntimeError(msg)
    return cfg


@contextlib.asynccontextmanager
async def open_aster_client(
    cfg: Settings, db_path: Path | None = None, *, timeout_s: float = 20.0
) -> AsyncIterator[tuple[Database, SqliteCredentials, httpx.AsyncClient, AsterClient]]:
    db = Database(db_path or cfg.db_path)
    await db.connect()
    await db.migrate()
    creds = SqliteCredentials(db, cfg.encryption_key_bytes(), trading_chain_id=cfg.trading_chain_id)
    await creds.load()
    http = httpx.AsyncClient(timeout=httpx.Timeout(timeout_s))
    lim = RateLimits(cfg.weight_limit_per_min, cfg.orders_limit_per_min, cfg.orders_limit_per_10s)
    client = AsterClient(http, cfg.rest_base_url, lim, creds, creds, NonceStore(db))
    try:
        yield db, creds, http, client
    finally:
        await http.aclose()
        await db.close()


def _read_account(conn: sqlite3.Connection, src_db: Path, aid: str) -> dict[str, Any]:
    acct = conn.execute("SELECT * FROM accounts WHERE id = ?", (aid,)).fetchone()
    if acct is None:
        raise KeyError(f"account {aid!r} not found in {src_db}")
    cred = conn.execute(
        "SELECT encrypted, algo, updated_at FROM credentials WHERE account_id = ?", (aid,)
    ).fetchone()
    if cred is None:
        raise KeyError(f"encrypted credentials for {aid!r} not found in {src_db}")
    scols = {str(r[1]) for r in conn.execute("PRAGMA table_info(copy_settings)").fetchall()}
    rb = "risk_base" if "risk_base" in scols else "'available_balance' AS risk_base"
    cs = conn.execute(
        f"SELECT risk_percent, max_leverage, max_entry_deviation_pct, {rb}, "
        "enabled, allow_new_entries FROM copy_settings WHERE account_id = ?",
        (aid,),
    ).fetchone()
    has_v = conn.execute(
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name='agent_validations'"
    ).fetchone()
    val = (
        conn.execute(
            "SELECT signer_address, can_read, can_perp_trade, can_withdraw, expired_ms, "
            "ip_whitelist, status, checked_at, last_error_code "
            "FROM agent_validations WHERE account_id = ?",
            (aid,),
        ).fetchone()
        if has_v
        else None
    )
    return {
        "account": dict(acct),
        "credential": {
            "encrypted": bytes(cred["encrypted"]),
            "algo": str(cred["algo"] or "AESGCM-v1"),
            "updated_at": str(cred["updated_at"] or datetime.now(UTC).isoformat()),
        },
        "copy_settings": dict(cs) if cs else None,
        "agent_validation": dict(val) if val else None,
    }


def read_source_account_readonly(src_db: Path, account_id: str) -> dict[str, Any]:
    with _open_ro(src_db) as conn:
        return _read_account(conn, src_db, account_id)


async def clone_account_snapshot(target_db: Database, aid: str, snap: dict[str, Any]) -> None:
    a, c = snap["account"], snap["credential"]
    mode = str(a.get("execution_mode") or "REAL")
    await AccountRepo(target_db).upsert(
        aid, str(a["role"]), str(a["label"]), str(a["user_address"]), execution_mode=mode
    )
    cols_sql = ", ".join(f"{col} = ?" for col in _EXTRA_COLS)
    vals = (
        int(a.get("enabled", 1)),
        str(a.get("identity_source") or "direct"),
        *(a.get(k) for k in _EXTRA_COLS),
        aid,
    )
    await target_db.execute_write(
        f"UPDATE accounts SET enabled = ?, identity_source = ?, {cols_sql} WHERE id = ?", vals
    )
    # Preserve algo verbatim so both AESGCM-v1 and AESGCM-v2 blobs decrypt cleanly.
    await target_db.execute_write(
        "INSERT INTO credentials(account_id, encrypted, algo, updated_at) VALUES (?, ?, ?, ?) "
        "ON CONFLICT(account_id) DO UPDATE SET encrypted=excluded.encrypted, "
        "algo=excluded.algo, updated_at=excluded.updated_at",
        (aid, c["encrypted"], c["algo"], c["updated_at"]),
    )
    if (s := snap["copy_settings"]) is not None:
        policy = RiskPolicy(
            risk_percent=Decimal(str(s["risk_percent"])),
            max_leverage=int(s["max_leverage"]),
            max_entry_deviation_pct=Decimal(str(s["max_entry_deviation_pct"])),
            enabled=bool(s.get("enabled", 1)),
            allow_new_entries=bool(s.get("allow_new_entries", 1)),
        )
        await SettingsRepo(target_db).upsert_policy(
            policy, aid, risk_base=str(s.get("risk_base") or "available_balance")
        )
    if (val := snap.get("agent_validation")) is not None:
        await AgentValidationRepo(target_db).upsert(aid, val)


async def clone_real_accounts_db(source_path: Path, run_path: Path) -> None:
    if run_path.exists():
        raise RuntimeError(f"refusing to overwrite existing run database: {run_path}")
    with _open_ro(source_path) as conn:
        cols = {str(r[1]) for r in conn.execute("PRAGMA table_info(accounts)").fetchall()}
        where = "WHERE COALESCE(execution_mode, 'REAL')='REAL'" if "execution_mode" in cols else ""
        ids = [str(r["id"]) for r in conn.execute(f"SELECT id FROM accounts {where} ORDER BY id")]
        if "main" not in ids:
            raise RuntimeError("source DB has no main account")
        snaps = [(aid, _read_account(conn, source_path, aid)) for aid in ids]
    prepare_private_db_path(run_path, exclusive=True)
    target = Database(run_path)
    await target.connect()
    try:
        await target.migrate()
        for aid, snap in snaps:
            await clone_account_snapshot(target, aid, snap)
    finally:
        await target.close()
    chmod_db_private(run_path)


def snap_down(v: Decimal, tick: Decimal) -> Decimal:
    return (v / tick).to_integral_value(rounding=ROUND_FLOOR) * tick


def snap_up(v: Decimal, step: Decimal) -> Decimal:
    return (v / step).to_integral_value(rounding=ROUND_CEILING) * step


def close_side(pos_amt: Decimal) -> Side:
    return Side.SELL if pos_amt > 0 else Side.BUY


def mask_address(address: str | None) -> str:
    s = (address or "").strip()
    return "—" if not s else (s if len(s) <= 10 else f"{s[:6]}…{s[-4:]}")


def sanitize_error_text(text: str, *, max_len: int = 160) -> str:
    for pat, repl in _REDACT_RES:
        text = pat.sub(repl, text)
    return " ".join(text.split())[:max_len]


def sanitize_error_message(exc: BaseException) -> str:
    n = type(exc).__name__
    if isinstance(exc, AsterError):
        return f"{n}(code={exc.code}, http={exc.http_status}): {sanitize_error_text(exc.msg)}"
    if isinstance(exc, ManagementError):
        return f"{n}(code={exc.code}): {sanitize_error_text(exc.msg)}"
    if isinstance(exc, httpx.HTTPStatusError):
        return f"{n}(http={exc.response.status_code if exc.response is not None else 'unknown'})"
    return n if isinstance(exc, httpx.HTTPError) else f"{n}: {sanitize_error_text(str(exc))}"


def write_private_json(path: Path, payload: dict[str, Any]) -> None:
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    tmp = path.with_name(f".{path.name}.{os.getpid()}.tmp")
    try:
        with os.fdopen(
            os.open(tmp, os.O_CREAT | os.O_TRUNC | os.O_WRONLY, 0o600), "w", encoding="utf-8"
        ) as fh:
            fh.write(json.dumps(payload, indent=2, sort_keys=True))
        os.replace(tmp, path)
        os.chmod(path, 0o600)
    except BaseException:
        tmp.unlink(missing_ok=True)
        raise


def order_req(
    sym: str,
    side: Side,
    kind: str,
    qty: Decimal,
    ps: PosSide,
    coid: str,
    ro: bool = False,
    stop_p: Decimal | None = None,
) -> PlaceOrderRequest:
    if stop_p is not None:
        return PlaceOrderRequest(
            symbol=sym,
            side=side,
            type=kind,
            quantity=qty,
            stop_price=stop_p,
            reduce_only=ro,
            position_side=ps,
            working_type="MARK_PRICE",
            new_client_order_id=coid[:36],
        )
    return PlaceOrderRequest(
        symbol=sym,
        side=side,
        type=kind,
        quantity=qty,
        reduce_only=ro,
        position_side=ps,
        new_order_resp_type="RESULT",
        new_client_order_id=coid[:36],
    )


async def audit_account_state(client: Any, aid: str, mode: str = "REAL") -> dict[str, Any]:
    poss, orders = await client.position_risk(aid), await client.open_orders(aid)
    live = [
        {"symbol": p.symbol, "position_side": p.position_side.value, "qty": str(p.position_amt)}
        for p in poss
        if p.position_amt != 0
    ]
    return {"mode": mode, "positions": live, "open_orders": [o.client_order_id for o in orders]}


async def recent_closed_refs(db: Database, account: str, limit: int) -> list[str]:
    rows = await db.fetchall(
        "SELECT public_ref FROM follower_episodes WHERE account_id=? AND environment='testnet' "
        "AND closed_at IS NOT NULL ORDER BY closed_at DESC LIMIT ?",
        (account, limit),
    )
    return [str(r["public_ref"]) for r in rows]
