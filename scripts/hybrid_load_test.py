"""Hybrid copy-trade load campaign.

The master and every REAL follower use signed Aster testnet calls. Additional
followers are seeded as SHADOW rows in a fresh SQLite database and execute
against the in-process ShadowExchange. The production coordinator, planner,
executor and journal are shared by both paths.

Safety properties:
- refuses a non-testnet REST URL or allow_mainnet=True;
- clones only encrypted REAL credentials into a 0600 run database;
- never creates credentials for SHADOW rows;
- refuses to start if real accounts are not flat and order-free;
- always attempts cleanup of real and shadow accounts in ``finally``.
"""

from __future__ import annotations

import argparse
import asyncio
import contextlib
import json
import os
import time
from dataclasses import replace
from datetime import UTC, datetime
from decimal import ROUND_CEILING, ROUND_FLOOR, Decimal
from pathlib import Path

import httpx

from copytradeaster.aster.rate_limits import RateLimits
from copytradeaster.aster.trading_api import AsterClient, AsterError, PlaceOrderRequest
from copytradeaster.config import Settings
from copytradeaster.credentials.service import SqliteCredentials
from copytradeaster.domain.models import PosSide, Side, SymbolFilters
from copytradeaster.storage.database import Database
from copytradeaster.storage.repositories import (
    AccountRepo,
    AgentValidationRepo,
    NonceStore,
    SettingsRepo,
)

SYMBOL = "SOLUSDT"
DEFAULT_STOP_PCT = Decimal("0.04")
DEFAULT_CYCLES = 100
DEFAULT_FOLLOWERS = 30
DEFAULT_TIMEOUT_S = 60.0
MIN_CYCLE_NOTIONAL_USDT = Decimal("25")
PERCENT_PRICE_ERROR_CODE = -4131


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="signed testnet + shadow copy load campaign")
    parser.add_argument("--source-db", type=Path, default=None)
    parser.add_argument("--run-db", type=Path, default=None)
    parser.add_argument("--report", type=Path, default=None)
    parser.add_argument("--symbol", type=str, default=SYMBOL)
    parser.add_argument("--followers", type=int, default=DEFAULT_FOLLOWERS)
    parser.add_argument("--max-followers", type=int, default=None)
    parser.add_argument("--cycles", type=int, default=DEFAULT_CYCLES)
    parser.add_argument("--quantity", type=Decimal, default=None)
    parser.add_argument("--stop-pct", type=Decimal, default=DEFAULT_STOP_PCT)
    parser.add_argument("--stop-distance", type=Decimal, default=None)
    parser.add_argument("--timeout", type=float, default=DEFAULT_TIMEOUT_S)
    return parser


def _chmod_db_private(db_path: Path) -> None:
    for candidate in (
        db_path,
        db_path.with_name(db_path.name + "-wal"),
        db_path.with_name(db_path.name + "-shm"),
    ):
        if candidate.exists():
            os.chmod(candidate, 0o600)


async def _clone_real_accounts(cfg: Settings, source_path: Path, run_path: Path) -> None:
    if run_path.exists():
        raise RuntimeError(f"refusing to overwrite existing run database: {run_path}")
    run_path.parent.mkdir(parents=True, exist_ok=True)
    fd = os.open(run_path, os.O_CREAT | os.O_EXCL | os.O_RDWR, 0o600)
    os.close(fd)
    source = Database(source_path)
    target = Database(run_path)
    await source.connect()
    await target.connect()
    try:
        await source.migrate()
        await target.migrate()
        account_repo = AccountRepo(target)
        source_settings = SettingsRepo(source)
        target_settings = SettingsRepo(target)
        source_validations = AgentValidationRepo(source)
        target_validations = AgentValidationRepo(target)
        rows = await source.fetchall(
            "SELECT id, role, label, user_address, enabled, identity_source, builder_address, "
            "builder_name, builder_max_fee_rate, builder_agent_expires_at_ms, "
            "builder_verified_at, builder_fee_policy FROM accounts "
            "WHERE COALESCE(execution_mode, 'REAL')='REAL' ORDER BY id"
        )
        if not any(str(row["id"]) == "main" for row in rows):
            raise RuntimeError("source DB has no main account")
        for row in rows:
            account_id = str(row["id"])
            await account_repo.upsert(
                account_id,
                str(row["role"]),
                str(row["label"]),
                str(row["user_address"]),
                execution_mode="REAL",
            )
            await target.execute_write(
                "UPDATE accounts SET enabled=?, identity_source=?, builder_address=?, "
                "builder_name=?, builder_max_fee_rate=?, builder_agent_expires_at_ms=?, "
                "builder_verified_at=?, builder_fee_policy=? WHERE id=?",
                (
                    int(row["enabled"]),
                    str(row["identity_source"] or "direct"),
                    row["builder_address"],
                    row["builder_name"],
                    row["builder_max_fee_rate"],
                    row["builder_agent_expires_at_ms"],
                    row["builder_verified_at"],
                    row["builder_fee_policy"],
                    account_id,
                ),
            )
            cred_row = await source.fetchone(
                "SELECT encrypted, algo, updated_at FROM credentials WHERE account_id=?",
                (account_id,),
            )
            if cred_row is None:
                raise RuntimeError(f"missing credentials row for {account_id!r} in {source_path}")
            # Preserve algo verbatim so both AESGCM-v1 and SEC-08 AESGCM-v2 blobs decrypt cleanly.
            await target.execute_write(
                "INSERT INTO credentials(account_id, encrypted, algo, updated_at) "
                "VALUES (?, ?, ?, ?) "
                "ON CONFLICT(account_id) DO UPDATE SET "
                "encrypted=excluded.encrypted, algo=excluded.algo, updated_at=excluded.updated_at",
                (
                    account_id,
                    bytes(cred_row["encrypted"]),
                    str(cred_row["algo"] or "AESGCM-v1"),
                    str(cred_row["updated_at"] or datetime.now(UTC).isoformat()),
                ),
            )
            policy = await source_settings.get_policy(account_id)
            if policy is not None:
                await target_settings.upsert_policy(policy, account_id)
            validation = await source_validations.get(account_id)
            if validation is not None:
                await target_validations.upsert(account_id, dict(validation))
    finally:
        await source.close()
        await target.close()
    _chmod_db_private(run_path)


async def _seed_shadow_followers(
    db_path: Path, total_followers: int, shadow_balance: Decimal = Decimal("1000")
) -> list[str]:
    del shadow_balance
    db = Database(db_path)
    await db.connect()
    try:
        await db.migrate()
        rows = await db.fetchall(
            "SELECT id FROM accounts WHERE role='follower' AND "
            "COALESCE(execution_mode, 'REAL')='REAL' ORDER BY id"
        )
        real_count = len(rows)
        if total_followers < real_count:
            raise RuntimeError(
                f"requested {total_followers} followers but source has {real_count} REAL followers"
            )
        shadow_count = total_followers - real_count
        account_repo = AccountRepo(db)
        settings = SettingsRepo(db)
        from copytradeaster.domain.models import RiskPolicy

        for index in range(1, shadow_count + 1):
            account_id = f"shadow-{index:03d}"
            await account_repo.upsert(
                account_id,
                "follower",
                account_id,
                f"shadow://{account_id}",
                execution_mode="SHADOW",
            )
            await settings.upsert_policy(
                RiskPolicy(
                    risk_percent=Decimal("0.01"),
                    max_leverage=20,
                    max_entry_deviation_pct=Decimal("0.01"),
                ),
                account_id,
            )
        return [str(row["id"]) for row in rows] + [
            f"shadow-{index:03d}" for index in range(1, shadow_count + 1)
        ]
    finally:
        await db.close()
    _chmod_db_private(db_path)


async def _real_account_ids(db_path: Path) -> list[str]:
    db = Database(db_path)
    await db.connect()
    try:
        rows = await db.fetchall(
            "SELECT id FROM accounts WHERE role='follower' AND "
            "COALESCE(execution_mode, 'REAL')='REAL' ORDER BY id"
        )
        return [str(row["id"]) for row in rows]
    finally:
        await db.close()


async def _preflight(cfg: Settings, db_path: Path) -> dict[str, bool]:
    """Read-only real-account gate before App.start can reconcile anything."""
    db = Database(db_path)
    await db.connect()
    await db.migrate()
    creds = SqliteCredentials(db, cfg.encryption_key_bytes())
    await creds.load()
    http = httpx.AsyncClient(timeout=httpx.Timeout(15.0))
    limiter = RateLimits(
        cfg.weight_limit_per_min,
        cfg.orders_limit_per_min,
        cfg.orders_limit_per_10s,
    )
    client = AsterClient(
        http,
        cfg.rest_base_url,
        limiter,
        creds,
        creds,
        NonceStore(db),
    )
    try:
        rows = await db.fetchall(
            "SELECT id FROM accounts WHERE COALESCE(execution_mode, 'REAL')='REAL' "
            "AND enabled=1 AND (role='master' OR role='follower') ORDER BY id"
        )
        modes: dict[str, bool] = {}
        for row in rows:
            account_id = str(row["id"])
            positions = await client.position_risk(account_id)
            orders = await client.open_orders(account_id)
            if any(p.position_amt != 0 for p in positions) or orders:
                raise RuntimeError(
                    f"preflight refused: {account_id} is not flat/order-free "
                    f"(positions={len(positions)}, orders={len(orders)})"
                )
            modes[account_id] = await client.get_position_mode(account_id)
        return modes
    finally:
        await http.aclose()
        await db.close()


def _snap_down(value: Decimal, tick: Decimal) -> Decimal:
    return (value / tick).to_integral_value(rounding=ROUND_FLOOR) * tick


def _snap_up(value: Decimal, step: Decimal) -> Decimal:
    return (value / step).to_integral_value(rounding=ROUND_CEILING) * step


async def _live_mark_price(client: AsterClient, symbol: str) -> Decimal:
    positions = await client.position_risk("main", symbol)
    for pos in positions:
        if pos.mark_price and pos.mark_price > 0:
            return pos.mark_price
    marks = await client.mark_prices([symbol])
    ticker = marks.get(symbol, Decimal(0))
    if ticker <= 0:
        raise RuntimeError(f"invalid live mark price for {symbol}: {ticker}")
    return ticker


def _auto_quantity(filters: SymbolFilters, mark_price: Decimal) -> Decimal:
    """Choose a small quantity valid for open + 50% partial resize on any symbol."""
    target_notional = max(MIN_CYCLE_NOTIONAL_USDT, filters.min_notional * Decimal("3"))
    raw_qty = target_notional / mark_price
    double_step = filters.step_size * 2
    qty = _snap_up(max(raw_qty, filters.min_qty * 2), double_step)
    half = _snap_down(qty / 2, filters.step_size)
    if half < filters.min_qty:
        qty = _snap_up(filters.min_qty * 2, double_step)
    return qty


def _compute_trigger_price(
    reference_price: Decimal,
    tick_size: Decimal,
    *,
    direction: int,
    pct: Decimal,
    absolute_distance: Decimal | None = None,
) -> Decimal:
    """Compute a tick-aligned SL (direction=-1) or TP (direction=+1) trigger price."""
    if reference_price <= 0:
        raise ValueError(f"reference_price must be positive, got {reference_price}")
    if absolute_distance is not None:
        raw = reference_price + (absolute_distance * direction)
    else:
        if pct <= 0 or pct >= Decimal("0.5"):
            raise ValueError(f"trigger pct must be in (0, 0.5), got {pct}")
        raw = reference_price * (Decimal(1) + pct * direction)
    price = _snap_down(raw, tick_size)
    if price <= 0:
        raise ValueError(f"computed trigger price is non-positive: {price}")
    return price


async def _position(client, account_id: str, symbol: str = SYMBOL) -> list:
    return [p for p in await client.position_risk(account_id, symbol) if p.position_amt != 0]


def _unknown_order_error(exc: Exception) -> bool:
    if isinstance(exc, TimeoutError):
        return True
    if not isinstance(exc, AsterError):
        return False
    if exc.code in {-1000, -1006, -1007} or exc.http_status in {503, 504}:
        return True
    message = exc.msg.lower()
    return exc.code == 0 and ("timeout" in message or "timed out" in message)


async def _master_position_abs(
    client,
    account_id: str,
    position_side: PosSide,
    *,
    symbol: str = SYMBOL,
) -> Decimal:
    positions = await client.position_risk(account_id, symbol)
    return sum(
        (abs(p.position_amt) for p in positions if p.position_side == position_side),
        Decimal(0),
    )


async def _submit_master_order(
    client,
    request: PlaceOrderRequest,
    retry_stats: dict[str, int],
) -> str:
    """Submit a master order with outcome-unknown recovery and bounded -4131 retry.

    A timed-out HTTP response is not treated as a safe rejection. The order is
    queried first; market requests additionally reconcile the actual position
    and retry only the residual quantity, preventing an accidental duplicate
    close/open. Transient exchange -4131 (PERCENT_PRICE) rejections never fill
    and retry with bounded backoff and a fresh clientOrderId.
    """
    current = request
    before_abs = await _master_position_abs(
        client, "main", request.position_side, symbol=request.symbol
    )
    requested_abs = abs(request.quantity or Decimal(0))
    target_abs = (
        before_abs + requested_abs
        if request.side == Side.BUY
        else max(before_abs - requested_abs, Decimal(0))
    )
    for attempt in range(3):
        try:
            order = await client.place_order("main", current)
            return order.client_order_id or current.new_client_order_id
        except Exception as exc:  # noqa: BLE001 - classify transient/unknown outcomes below
            if isinstance(exc, AsterError) and exc.code == PERCENT_PRICE_ERROR_CODE:
                retry_stats["percent_price_retries"] = (
                    retry_stats.get("percent_price_retries", 0) + 1
                )
                if attempt == 2:
                    raise
                await asyncio.sleep(0.8 * (attempt + 1))
                retry_stats["retries"] += 1
                current = replace(
                    current,
                    new_client_order_id=f"{request.new_client_order_id}-p{attempt + 2}"[:36],
                )
                continue
            if not _unknown_order_error(exc):
                raise
            retry_stats["unknown_outcomes"] += 1
            for probe in range(3):
                await asyncio.sleep(0.4 * (probe + 1))
                found = await client.query_order(
                    "main", current.symbol, orig_client_order_id=current.new_client_order_id
                )
                if found is not None:
                    retry_stats["resolved_by_query"] += 1
                    return found.client_order_id
                if current.type != "MARKET":
                    continue
                actual_abs = await _master_position_abs(
                    client, "main", current.position_side, symbol=current.symbol
                )
                if current.side == Side.BUY and actual_abs >= target_abs:
                    retry_stats["resolved_by_position"] += 1
                    return current.new_client_order_id
                if current.side == Side.SELL and actual_abs <= target_abs:
                    retry_stats["resolved_by_position"] += 1
                    return current.new_client_order_id
                if current.side == Side.BUY and before_abs < actual_abs < target_abs:
                    current = replace(current, quantity=target_abs - actual_abs)
                    retry_stats["partial_residuals"] += 1
                    break
                if current.side == Side.SELL and target_abs < actual_abs < before_abs:
                    current = replace(current, quantity=actual_abs - target_abs)
                    retry_stats["partial_residuals"] += 1
                    break
            if attempt == 2:
                raise
            retry_stats["retries"] += 1
            current = replace(
                current,
                new_client_order_id=f"{request.new_client_order_id}-r{attempt + 2}"[:36],
            )
    raise RuntimeError("master order retry loop exhausted")


async def _cancel_master_order(
    client, symbol: str, client_order_id: str, retry_stats: dict[str, int]
) -> None:
    for attempt in range(3):
        try:
            await client.cancel_order("main", symbol, orig_client_order_id=client_order_id)
            return
        except AsterError as exc:
            if exc.code == -2011:
                return
            if not _unknown_order_error(exc):
                raise
            retry_stats["unknown_outcomes"] += 1
            await asyncio.sleep(0.5 * (attempt + 1))
            found = await client.query_order("main", symbol, orig_client_order_id=client_order_id)
            if found is None or found.status in {"CANCELED", "EXPIRED", "FILLED"}:
                retry_stats["resolved_by_query"] += 1
                return
            retry_stats["retries"] += 1
    raise RuntimeError(f"could not cancel master order {client_order_id}")


def _observer_poll_interval(follower_count: int) -> float:
    """Scale observer polling so 30-REAL-follower checks never starve App's request limiter."""
    if follower_count <= 5:
        return 0.5
    return max(2.0, 0.25 * follower_count)


async def _wait_until(predicate, timeout: float, description: str, interval: float = 0.15):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        result = await predicate()
        if result:
            return result
        await asyncio.sleep(interval)
    raise TimeoutError(f"timed out waiting for {description}")


async def _follower_matches(
    fr,
    want_open: bool,
    want_protection: bool | None,
    *,
    symbol: str,
) -> bool:
    positions, orders = await asyncio.gather(
        fr.client.position_risk(fr.account_id, symbol),
        fr.client.open_orders(fr.account_id, symbol),
    )
    held = any(p.position_amt != 0 for p in positions)
    if held != want_open:
        return False
    if want_protection is not None:
        protections = [
            o
            for o in orders
            if o.type in {"STOP_MARKET", "STOP", "TAKE_PROFIT_MARKET", "TAKE_PROFIT"}
        ]
        if bool(protections) != want_protection:
            return False
    return True


async def _follower_state(
    app,
    want_open: bool,
    want_protection: bool | None = None,
    *,
    symbol: str = SYMBOL,
) -> bool:
    async def wait_for_generation(fr) -> None:
        await app.executor.wait_until_idle(fr.account_id)
        async with fr.lock:
            return

    await asyncio.gather(*(wait_for_generation(fr) for fr in app.followers))
    if not app._ingest_queue.empty():
        return False
    for fr in app.followers:
        if not await _follower_matches(fr, want_open, want_protection, symbol=symbol):
            return False
    return True


async def _follower_protection_complete(app, *, symbol: str = SYMBOL) -> bool:
    """Every live leg has one full bot protection under the exchange contract."""
    for fr in app.followers:
        positions, orders = await asyncio.gather(
            fr.client.position_risk(fr.account_id, symbol),
            fr.client.open_orders(fr.account_id, symbol),
        )
        for position in (p for p in positions if p.position_amt != 0):
            matching = [
                order
                for order in orders
                if order.type in {"STOP_MARKET", "STOP"}
                and order.client_order_id.startswith("ct")
                and order.position_side in {position.position_side, PosSide.BOTH}
            ]
            if len(matching) != 1:
                return False
            protection = matching[0]
            if protection.type == "STOP_MARKET":
                if not protection.close_position:
                    return False
            elif protection.orig_qty != abs(position.position_amt):
                return False
    return True


async def _wait_follower_state_with_recovery(
    app,
    main,
    *,
    want_open: bool,
    want_protection: bool | None,
    timeout: float,
    description: str,
    retry_stats: dict[str, int],
    symbol: str = SYMBOL,
) -> None:
    """Wait for fan-out and use a scoped master snapshot if WS delivery lags."""
    started = time.monotonic()
    recovered = False
    follower_count = len(app.followers)
    poll_interval = _observer_poll_interval(follower_count)
    recovery_after_s = max(8.0, 0.5 * follower_count)
    matched: set[str] = set()
    polls = 0

    async def _wait_idle(fr) -> None:
        await app.executor.wait_until_idle(fr.account_id)
        async with fr.lock:
            return

    while time.monotonic() - started < timeout:
        await asyncio.gather(*(_wait_idle(fr) for fr in app.followers))
        if app._ingest_queue.empty():
            polls += 1
            pending = [fr for fr in app.followers if fr.account_id not in matched]
            for fr in pending:
                if await _follower_matches(fr, want_open, want_protection, symbol=symbol):
                    matched.add(fr.account_id)
            if len(matched) == follower_count:
                if polls == 1 or await _follower_state(
                    app, want_open, want_protection, symbol=symbol
                ):
                    return
                matched.clear()
        if not recovered and time.monotonic() - started >= recovery_after_s:
            master_positions = await _position(main, "main", symbol=symbol)
            if (want_open and master_positions) or (not want_open and not master_positions):
                await app.projector.rebuild_full(main, "main")
                await app.reconciler.reconcile(
                    app.projector.state,
                    reason=f"hybrid-load-authoritative:{description}",
                    snapshot_scope={symbol},
                )
                retry_stats["authoritative_recoveries"] += 1
                recovered = True
        await asyncio.sleep(poll_interval)
    raise TimeoutError(f"timed out waiting for {description}")


def _extract_command_symbol(payload_raw: str | None) -> str:
    if not payload_raw:
        return ""
    try:
        parsed = json.loads(payload_raw)
    except ValueError:
        return ""
    return str(parsed.get("symbol") or "") if isinstance(parsed, dict) else ""


async def _classify_journal_health(db: Database) -> dict[str, object]:
    """Distinguish transient healed failures from unhealed failures and in-flight rows."""
    rows = await db.fetchall(
        "SELECT command_key, account_id, kind, payload, status, last_error, created_at, updated_at "
        "FROM execution_commands ORDER BY created_at ASC, command_key ASC"
    )
    status_counts: dict[str, int] = {}
    in_flight: list[dict[str, str]] = []
    entries: list[dict[str, str]] = []
    for row in rows:
        status = str(row["status"])
        status_counts[status] = status_counts.get(status, 0) + 1
        entry = {
            "command_key": str(row["command_key"]),
            "account_id": str(row["account_id"]),
            "kind": str(row["kind"]),
            "symbol": _extract_command_symbol(row["payload"]),
            "status": status,
            "last_error": str(row["last_error"] or ""),
            "updated_at": str(row["updated_at"]),
        }
        entries.append(entry)
        if status in {"PENDING", "SENDING", "SUBMITTED", "UNKNOWN"}:
            in_flight.append(entry)

    healed_failures: list[dict[str, str]] = []
    unhealed_failures: list[dict[str, str]] = []
    for index, entry in enumerate(entries):
        if entry["status"] != "FAILED":
            continue
        later = entries[index + 1 :]
        healed = any(
            candidate["status"] == "CONFIRMED"
            and candidate["account_id"] == entry["account_id"]
            and candidate["symbol"] == entry["symbol"]
            and (
                candidate["kind"] == entry["kind"]
                or candidate["kind"] in {"MARKET_CLOSE", "CANCEL_ORDER"}
            )
            for candidate in later
        )
        if healed:
            healed_failures.append(entry)
        else:
            unhealed_failures.append(entry)

    return {
        "status_counts": status_counts,
        "in_flight_count": len(in_flight),
        "healed_failure_count": len(healed_failures),
        "unhealed_failure_count": len(unhealed_failures),
        "in_flight": in_flight[:20],
        "healed_failures": healed_failures[:20],
        "unhealed_failures": unhealed_failures[:20],
    }


async def _cancel_all(client, account_id: str) -> bool:
    orders = await client.open_orders(account_id)
    for order in orders:
        with contextlib.suppress(Exception):
            await client.cancel_order(
                account_id, order.symbol, orig_client_order_id=order.client_order_id
            )
    return bool(orders)


async def _flatten_account(client, account_id: str, coid_prefix: str) -> None:
    had_orders = await _cancel_all(client, account_id)
    had_positions = False
    for index, position in enumerate(await client.position_risk(account_id)):
        if position.position_amt == 0:
            continue
        had_positions = True
        side = Side.SELL if position.position_amt > 0 else Side.BUY
        reduce_only = position.position_side == PosSide.BOTH
        await client.place_order(
            account_id,
            PlaceOrderRequest(
                symbol=position.symbol,
                side=side,
                type="MARKET",
                quantity=abs(position.position_amt),
                reduce_only=reduce_only,
                position_side=position.position_side,
                new_order_resp_type="RESULT",
                new_client_order_id=f"{coid_prefix}-{index}-{int(time.time() * 1000)}"[:36],
            ),
        )
    if had_orders or had_positions:
        await _cancel_all(client, account_id)


async def _cleanup_and_audit_standalone(
    cfg: Settings,
    db_path: Path,
    original_modes: dict[str, bool],
    *,
    shadow_errors: list[str] | None = None,
    shadow_audit: dict[str, object] | None = None,
) -> tuple[dict[str, object], dict[str, object]]:
    """Flatten, restore modes, and audit all REAL accounts AFTER App.stop()."""
    errors: list[str] = list(shadow_errors or [])
    audit_rows: dict[str, object] = dict(shadow_audit or {})
    db = Database(db_path)
    await db.connect()
    await db.migrate()
    creds = SqliteCredentials(db, cfg.encryption_key_bytes(), trading_chain_id=cfg.trading_chain_id)
    await creds.load()
    http = httpx.AsyncClient(timeout=httpx.Timeout(20.0))
    limiter = RateLimits(
        cfg.weight_limit_per_min,
        cfg.orders_limit_per_min,
        cfg.orders_limit_per_10s,
    )
    client = AsterClient(
        http,
        cfg.rest_base_url,
        limiter,
        creds,
        creds,
        NonceStore(db),
    )
    try:
        rows = await db.fetchall(
            "SELECT id, role FROM accounts WHERE COALESCE(execution_mode, 'REAL')='REAL' "
            "AND enabled=1 AND (role='master' OR role='follower') ORDER BY id"
        )
        row_ids = [str(r["id"]) for r in rows]
        real_ids = (["main"] if "main" in row_ids else []) + [
            aid for aid in row_ids if aid != "main"
        ]
        for account_id in real_ids:
            try:
                await _flatten_account(client, account_id, "hl-clean")
            except Exception as exc:  # noqa: BLE001 - cleanup must continue all accounts
                errors.append(f"{account_id}: {exc}")
        for account_id in real_ids:
            wanted = original_modes.get(account_id)
            if wanted is None:
                continue
            try:
                current = await client.get_position_mode(account_id)
                if current != wanted:
                    await client.set_position_mode(account_id, wanted)
            except Exception as exc:  # noqa: BLE001
                errors.append(f"{account_id}: restore mode: {exc}")
        for account_id in real_ids:
            try:
                positions = await client.position_risk(account_id)
                orders = await client.open_orders(account_id)
                audit_rows[account_id] = {
                    "mode": "REAL",
                    "positions": [
                        {
                            "symbol": p.symbol,
                            "position_side": p.position_side.value,
                            "qty": str(p.position_amt),
                        }
                        for p in positions
                        if p.position_amt != 0
                    ],
                    "open_orders": [o.client_order_id for o in orders],
                }
            except Exception as exc:  # noqa: BLE001
                errors.append(f"{account_id}: final audit: {exc}")
    finally:
        await http.aclose()
        await db.close()
    return {"errors": errors}, audit_rows


async def _cleanup(app, original_modes: dict[str, bool]) -> dict[str, object]:
    real = [fr for fr in app.followers if fr.execution_mode == "REAL"]
    shadow = [fr for fr in app.followers if fr.execution_mode == "SHADOW"]
    errors: list[str] = []
    for account_id in ["main"] + [fr.account_id for fr in real]:
        try:
            await _flatten_account(
                app.master_client
                if account_id == "main"
                else next(fr.client for fr in real if fr.account_id == account_id),
                account_id,
                "hl-clean",
            )
        except Exception as exc:  # noqa: BLE001 - cleanup must continue all accounts
            errors.append(f"{account_id}: {exc}")
    for fr in shadow:
        try:
            await _flatten_account(fr.client, fr.account_id, "hs-clean")
        except Exception as exc:  # noqa: BLE001
            errors.append(f"{fr.account_id}: {exc}")
    for fr in real:
        wanted = original_modes.get(fr.account_id)
        if wanted is None:
            continue
        try:
            current = await fr.client.get_position_mode(fr.account_id)
            if current != wanted:
                await fr.client.set_position_mode(fr.account_id, wanted)
        except Exception as exc:  # noqa: BLE001
            errors.append(f"{fr.account_id}: restore mode: {exc}")
    if "main" in original_modes:
        try:
            current = await app.master_client.get_position_mode("main")
            if current != original_modes["main"]:
                await app.master_client.set_position_mode("main", original_modes["main"])
        except Exception as exc:  # noqa: BLE001
            errors.append(f"main: restore mode: {exc}")
    return {"errors": errors}


async def _audit(app) -> dict[str, object]:
    rows: dict[str, object] = {}
    for account_id, client in [("main", app.master_client)] + [
        (fr.account_id, fr.client) for fr in app.followers
    ]:
        positions = await client.position_risk(account_id)
        orders = await client.open_orders(account_id)
        rows[account_id] = {
            "mode": "SHADOW"
            if any(
                fr.account_id == account_id and fr.execution_mode == "SHADOW"
                for fr in app.followers
            )
            else "REAL",
            "positions": [
                {
                    "symbol": p.symbol,
                    "position_side": p.position_side.value,
                    "qty": str(p.position_amt),
                }
                for p in positions
                if p.position_amt != 0
            ],
            "open_orders": [o.client_order_id for o in orders],
        }
    return rows


async def run(args: argparse.Namespace) -> dict[str, object]:
    cfg = Settings()
    if not cfg.is_testnet or cfg.allow_mainnet:
        raise RuntimeError(
            f"load run is testnet-only, got rest_base_url={cfg.rest_base_url!r}, "
            f"allow_mainnet={cfg.allow_mainnet!r}"
        )
    if args.followers <= 0 or args.cycles <= 0:
        raise ValueError("followers and cycles must be positive")
    if args.quantity is not None and args.quantity <= 0:
        raise ValueError("quantity must be positive")
    if args.max_followers is not None and args.max_followers < args.followers:
        raise ValueError("--max-followers must be >= --followers")
    symbol = args.symbol.upper().strip()
    source_db = args.source_db or cfg.db_path
    stamp = datetime.now(UTC).strftime("%Y%m%dT%H%M%SZ")
    run_db = args.run_db or Path("data") / f"hybrid-load-{stamp}.sqlite3"
    report_path = args.report or run_db.with_suffix(".json")
    await _clone_real_accounts(cfg, source_db, run_db)
    await _seed_shadow_followers(run_db, args.followers)
    original_modes = await _preflight(cfg, run_db)

    effective_max_followers = (
        args.max_followers
        if args.max_followers is not None
        else max(cfg.max_followers, args.followers)
    )
    run_cfg = cfg.model_copy(
        update={
            "db_path": run_db,
            "max_followers": effective_max_followers,
            "shadow_accounts_enabled": True,
            "shadow_auto_trigger_conditionals": False,
            "log_level": "WARNING",
            "follower_snapshot_symbols": [symbol],
        }
    )
    from copytradeaster.app import App

    app = App(run_cfg)
    # Per-command console notifications make multi-follower runs unreadable; the JSON
    # progress and durable journal remain the authoritative load evidence.
    app.coordinator._on_notify = None
    app.executor._on_confirmed = None
    started = True
    cycles: list[dict[str, object]] = []
    cleanup: dict[str, object] = {"errors": ["not-run"]}
    result: dict[str, object] = {
        "symbol": symbol,
        "run_db": str(run_db),
        "cycles_requested": args.cycles,
        "cycles_completed": 0,
    }
    try:
        await app.start()
        real_follower_ids = [fr.account_id for fr in app.followers if fr.execution_mode == "REAL"]
        shadow_follower_ids = [
            fr.account_id for fr in app.followers if fr.execution_mode == "SHADOW"
        ]
        if len(app.followers) != args.followers:
            raise RuntimeError(
                f"follower count mismatch: expected {args.followers}, got {len(app.followers)}"
            )
        info = await app.master_client.exchange_info(force=True)
        filters = info.tradable_filters()[symbol]
        live_mark = await _live_mark_price(app.master_client, symbol)
        quantity = (
            _snap_down(args.quantity, filters.step_size)
            if args.quantity is not None
            else _auto_quantity(filters, live_mark)
        )
        if quantity < filters.min_qty or quantity * live_mark < filters.min_notional:
            raise RuntimeError(
                f"quantity {quantity} @ mark {live_mark} does not pass {symbol} filters"
            )
        hedge = await app.master_client.get_position_mode("main")
        position_side = PosSide.LONG if hedge else PosSide.BOTH
        main = app.master_client
        master_retry_stats = {
            "unknown_outcomes": 0,
            "resolved_by_query": 0,
            "resolved_by_position": 0,
            "partial_residuals": 0,
            "percent_price_retries": 0,
            "retries": 0,
            "authoritative_recoveries": 0,
        }

        for cycle in range(1, args.cycles + 1):
            started_at = time.monotonic()
            open_coid = f"hl-open-{cycle}-{int(time.time() * 1000)}"[:36]
            stop_coid = f"hl-stop-{cycle}-{int(time.time() * 1000)}"[:36]
            close_coid = f"hl-close-{cycle}-{int(time.time() * 1000)}"[:36]
            await _submit_master_order(
                main,
                PlaceOrderRequest(
                    symbol=symbol,
                    side=Side.BUY,
                    type="MARKET",
                    quantity=quantity,
                    position_side=position_side,
                    new_order_resp_type="RESULT",
                    new_client_order_id=open_coid,
                ),
                master_retry_stats,
            )
            await _wait_until(
                lambda: _position(main, "main", symbol=symbol),
                args.timeout,
                f"main open cycle {cycle}",
            )
            position = (await _position(main, "main", symbol=symbol))[0]
            ref_price = position.mark_price if position.mark_price > 0 else position.entry_price
            stop_price = _compute_trigger_price(
                ref_price,
                filters.tick_size,
                direction=-1,
                pct=args.stop_pct,
                absolute_distance=args.stop_distance,
            )
            live_stop_coid = await _submit_master_order(
                main,
                PlaceOrderRequest(
                    symbol=symbol,
                    side=Side.SELL,
                    type="STOP_MARKET",
                    quantity=abs(position.position_amt),
                    stop_price=stop_price,
                    reduce_only=not hedge,
                    position_side=position_side,
                    working_type="MARK_PRICE",
                    new_client_order_id=stop_coid,
                ),
                master_retry_stats,
            )
            await _wait_follower_state_with_recovery(
                app,
                main,
                want_open=True,
                want_protection=True,
                timeout=args.timeout,
                description=f"follower open/protection cycle {cycle}",
                retry_stats=master_retry_stats,
                symbol=symbol,
            )
            if not await _follower_protection_complete(app, symbol=symbol):
                raise RuntimeError(f"incomplete follower protection after open, cycle {cycle}")

            resize_qty = _snap_down(abs(position.position_amt) / 2, filters.step_size)
            if resize_qty < filters.min_qty:
                raise RuntimeError(
                    f"quantity {position.position_amt} is too small for resize phase"
                )
            await _submit_master_order(
                main,
                PlaceOrderRequest(
                    symbol=symbol,
                    side=Side.SELL,
                    type="MARKET",
                    quantity=resize_qty,
                    reduce_only=not hedge,
                    position_side=position_side,
                    new_order_resp_type="RESULT",
                    new_client_order_id=f"hl-reduce-{cycle}-{time.time_ns()}"[:36],
                ),
                master_retry_stats,
            )
            await _wait_follower_state_with_recovery(
                app,
                main,
                want_open=True,
                want_protection=True,
                timeout=args.timeout,
                description=f"follower reduce/protection cycle {cycle}",
                retry_stats=master_retry_stats,
                symbol=symbol,
            )
            if not await _follower_protection_complete(app, symbol=symbol):
                raise RuntimeError(f"incomplete follower protection after reduce, cycle {cycle}")

            await _submit_master_order(
                main,
                PlaceOrderRequest(
                    symbol=symbol,
                    side=Side.BUY,
                    type="MARKET",
                    quantity=resize_qty,
                    position_side=position_side,
                    new_order_resp_type="RESULT",
                    new_client_order_id=f"hl-grow-{cycle}-{time.time_ns()}"[:36],
                ),
                master_retry_stats,
            )
            await _wait_follower_state_with_recovery(
                app,
                main,
                want_open=True,
                want_protection=True,
                timeout=args.timeout,
                description=f"follower grow/protection cycle {cycle}",
                retry_stats=master_retry_stats,
                symbol=symbol,
            )
            if not await _follower_protection_complete(app, symbol=symbol):
                raise RuntimeError(f"incomplete follower protection after grow, cycle {cycle}")

            position = (await _position(main, "main", symbol=symbol))[0]
            stop_orders = await main.open_orders("main", symbol)
            live_stop = next((o for o in stop_orders if o.client_order_id == live_stop_coid), None)
            if live_stop is None:
                raise RuntimeError(f"master stop disappeared before cancel, cycle {cycle}")
            await _cancel_master_order(main, symbol, live_stop.client_order_id, master_retry_stats)
            await asyncio.sleep(0.5)
            await _submit_master_order(
                main,
                PlaceOrderRequest(
                    symbol=symbol,
                    side=Side.SELL,
                    type="MARKET",
                    quantity=abs(position.position_amt),
                    reduce_only=not hedge,
                    position_side=position_side,
                    new_order_resp_type="RESULT",
                    new_client_order_id=close_coid,
                ),
                master_retry_stats,
            )
            await _wait_follower_state_with_recovery(
                app,
                main,
                want_open=False,
                want_protection=False,
                timeout=args.timeout,
                description=f"follower flat cycle {cycle}",
                retry_stats=master_retry_stats,
                symbol=symbol,
            )
            if app._ingest_dropped:
                raise RuntimeError(f"master ingest dropped {app._ingest_dropped} events")
            elapsed = time.monotonic() - started_at
            cycles.append({"cycle": cycle, "elapsed_s": round(elapsed, 3)})
            if cycle % 10 == 0 or cycle == 1:
                print(
                    json.dumps(
                        {
                            "symbol": symbol,
                            "progress": f"{cycle}/{args.cycles}",
                            "elapsed_s": round(elapsed, 3),
                            "real_followers": len(real_follower_ids),
                            "shadow_followers": len(shadow_follower_ids),
                        },
                        sort_keys=True,
                    ),
                    flush=True,
                )

        journal_health = await _classify_journal_health(app.db)
        final_audit = await _audit(app)
        if journal_health["in_flight_count"] or journal_health["unhealed_failure_count"]:
            raise RuntimeError(
                "unhealed or in-flight execution journal rows: "
                f"in_flight={journal_health['in_flight_count']}, "
                f"unhealed_failures={journal_health['unhealed_failure_count']}, "
                f"healed_failures={journal_health['healed_failure_count']}"
            )
        dirty_accounts = {
            account_id: state
            for account_id, state in final_audit.items()
            if state["positions"] or state["open_orders"]  # type: ignore[index]
        }
        if dirty_accounts:
            raise RuntimeError(f"pre-cleanup audit is not flat/order-free: {dirty_accounts}")
        shadow_metrics = dict(app.shadow_exchange.metrics)
        elapsed_values = sorted(float(cycle["elapsed_s"]) for cycle in cycles)

        def percentile(fraction: float) -> float:
            index = min(int((len(elapsed_values) - 1) * fraction), len(elapsed_values) - 1)
            return elapsed_values[index]

        result = {
            "started_at": datetime.now(UTC).isoformat(),
            "symbol": symbol,
            "quantity": str(quantity),
            "rest_base_url": run_cfg.rest_base_url,
            "run_db": str(run_db),
            "max_followers_effective": effective_max_followers,
            "followers_requested": args.followers,
            "followers_loaded": len(app.followers),
            "real_followers": real_follower_ids,
            "shadow_followers": shadow_follower_ids,
            "cycles_requested": args.cycles,
            "cycles_completed": len(cycles),
            "cycles": cycles,
            "cycle_latency_s": {
                "p50": percentile(0.50),
                "p95": percentile(0.95),
                "max": max(elapsed_values),
            },
            "command_counts_before_cleanup": journal_health["status_counts"],
            "journal_health": journal_health,
            "master_retry_stats": master_retry_stats,
            "shadow_signed_requests": app.shadow_exchange.signed_requests,
            "shadow_metrics": shadow_metrics,
            "ingest_dropped": app._ingest_dropped,
            "audit_before_cleanup": final_audit,
        }
    except Exception as exc:
        result["error"] = f"{type(exc).__name__}: {exc}"
        result["cycles_completed"] = len(cycles)
        result["cycles"] = cycles
        result["master_retry_stats"] = locals().get("master_retry_stats", {})
        raise
    finally:
        if started:
            shadow_errors: list[str] = []
            shadow_audit: dict[str, object] = {}
            for fr in [f for f in app.followers if f.execution_mode == "SHADOW"]:
                try:
                    await _flatten_account(fr.client, fr.account_id, "hs-clean")
                    positions = await fr.client.position_risk(fr.account_id)
                    orders = await fr.client.open_orders(fr.account_id)
                    shadow_audit[fr.account_id] = {
                        "mode": "SHADOW",
                        "positions": [
                            {
                                "symbol": p.symbol,
                                "position_side": p.position_side.value,
                                "qty": str(p.position_amt),
                            }
                            for p in positions
                            if p.position_amt != 0
                        ],
                        "open_orders": [o.client_order_id for o in orders],
                    }
                except Exception as exc:  # noqa: BLE001
                    shadow_errors.append(f"{fr.account_id}: {exc}")
            try:
                await app.stop()
            except Exception as exc:  # noqa: BLE001 - still run standalone cleanup
                shadow_errors.append(f"app.stop: {exc}")
            cleanup, audit_after = await _cleanup_and_audit_standalone(
                run_cfg,
                run_db,
                original_modes,
                shadow_errors=shadow_errors,
                shadow_audit=shadow_audit,
            )
            result["cleanup"] = cleanup
            result["audit_after_cleanup"] = audit_after
        else:
            result = {
                "symbol": symbol,
                "run_db": str(run_db),
                "cycles_requested": args.cycles,
                "cycles_completed": 0,
                "cleanup": cleanup,
            }
        report_path.parent.mkdir(parents=True, exist_ok=True)
        report_path.write_text(json.dumps(result, indent=2, sort_keys=True), encoding="utf-8")
    return result


async def _main() -> int:
    args = _parser().parse_args()
    result = await run(args)
    print(json.dumps(result, indent=2, sort_keys=True))
    return 0 if not result.get("cleanup", {}).get("errors") else 1


if __name__ == "__main__":
    raise SystemExit(asyncio.run(_main()))
