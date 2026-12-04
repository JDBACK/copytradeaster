from __future__ import annotations

import argparse
import asyncio
import contextlib
import json
import time
from dataclasses import replace
from datetime import UTC, datetime
from decimal import Decimal
from pathlib import Path
from typing import Any

import _common as _cm

from copytradeaster.aster.trading_api import AsterClient, AsterError, PlaceOrderRequest
from copytradeaster.config import Settings
from copytradeaster.domain.models import PosSide, Side, SymbolFilters
from copytradeaster.storage.database import Database

SYMBOL = "SOLUSDT"
MIN_CYCLE_NOTIONAL_USDT = Decimal("25")
PERCENT_PRICE_ERROR_CODE = -4131
_RETRY_KEYS = (
    "unknown_outcomes",
    "resolved_by_query",
    "resolved_by_position",
    "partial_residuals",
    "percent_price_retries",
    "retries",
    "authoritative_recoveries",
)


def empty_retry_stats() -> dict[str, int]:
    return dict.fromkeys(_RETRY_KEYS, 0)


def add_campaign_args(
    p: argparse.ArgumentParser, *, cycles: int, timeout: float, stop_pct: Decimal
) -> argparse.ArgumentParser:
    p.add_argument("--source-db", type=Path, default=None)
    p.add_argument("--run-db", type=Path, default=None)
    p.add_argument("--report", type=Path, default=None)
    p.add_argument("--symbol", default=SYMBOL)
    p.add_argument("--cycles", type=int, default=cycles)
    p.add_argument("--quantity", type=Decimal, default=None)
    p.add_argument("--stop-pct", type=Decimal, default=stop_pct)
    p.add_argument("--timeout", type=float, default=timeout)
    p.add_argument("--max-followers", type=int, default=None)
    return p


def campaign_paths(args: argparse.Namespace, prefix: str) -> tuple[str, Path, Path]:
    sym = args.symbol.upper().strip()
    stamp = datetime.now(UTC).strftime("%Y%m%dT%H%M%SZ")
    run_db = args.run_db or Path("data") / f"{prefix}-{stamp}.sqlite3"
    return sym, run_db, args.report or run_db.with_suffix(".json")


async def prepare_symbol(
    main: AsterClient, symbol: str, req_qty: Decimal | None
) -> tuple[SymbolFilters, Decimal, Decimal, bool, PosSide]:
    flt = (await main.exchange_info(force=True)).tradable_filters()[symbol]
    marks = [
        p.mark_price
        for p in await main.position_risk("main", symbol)
        if p.mark_price and p.mark_price > 0
    ]
    mark = marks[0] if marks else (await main.mark_prices([symbol])).get(symbol, Decimal(0))
    if mark <= 0:
        raise RuntimeError(f"invalid live mark price for {symbol}: {mark}")
    if req_qty is not None:
        qty = _cm.snap_down(req_qty, flt.step_size)
    else:
        target = max(MIN_CYCLE_NOTIONAL_USDT, flt.min_notional * 3)
        dstep = flt.step_size * 2
        qty = _cm.snap_up(max(target / mark, flt.min_qty * 2), dstep)
        if _cm.snap_down(qty / 2, flt.step_size) < flt.min_qty:
            qty = _cm.snap_up(flt.min_qty * 2, dstep)
    hedge = await main.get_position_mode("main")
    return flt, mark, qty, hedge, (PosSide.LONG if hedge else PosSide.BOTH)


def compute_trigger_price(
    ref: Decimal, tick: Decimal, direction: int, pct: Decimal, abs_dist: Decimal | None = None
) -> Decimal:
    if ref <= 0:
        raise ValueError(f"reference_price must be positive, got {ref}")
    if abs_dist is None and not (Decimal(0) < pct < Decimal("0.5")):
        raise ValueError(f"trigger pct must be in (0, 0.5), got {pct}")
    raw = (
        ref + abs_dist * direction if abs_dist is not None else ref * (Decimal(1) + pct * direction)
    )
    price = _cm.snap_down(raw, tick)
    if price <= 0:
        raise ValueError(f"computed trigger price is non-positive: {price}")
    return price


async def position(client: Any, aid: str, symbol: str = SYMBOL) -> list[Any]:
    return [p for p in await client.position_risk(aid, symbol) if p.position_amt != 0]


def unknown_order_error(exc: Exception) -> bool:
    if isinstance(exc, TimeoutError):
        return True
    if not isinstance(exc, AsterError):
        return False
    if exc.code in {-1000, -1006, -1007} or exc.http_status in {503, 504}:
        return True
    return exc.code == 0 and any(k in exc.msg.lower() for k in ("timeout", "timed out"))


async def _master_abs(client: Any, ps: PosSide, symbol: str) -> Decimal:
    rows = await client.position_risk("main", symbol)
    return sum((abs(p.position_amt) for p in rows if p.position_side == ps), Decimal(0))


async def submit_master_order(client: Any, req: PlaceOrderRequest, stats: dict[str, int]) -> str:
    cur, base_id = req, req.new_client_order_id
    before = await _master_abs(client, req.position_side, req.symbol)
    req_abs = abs(req.quantity or Decimal(0))
    target = before + req_abs if req.side == Side.BUY else max(before - req_abs, Decimal(0))
    for i in range(3):
        try:
            order = await client.place_order("main", cur)
            return order.client_order_id or cur.new_client_order_id
        except Exception as exc:
            if isinstance(exc, AsterError) and exc.code == PERCENT_PRICE_ERROR_CODE:
                stats["percent_price_retries"] = stats.get("percent_price_retries", 0) + 1
                if i == 2:
                    raise
                await asyncio.sleep(0.8 * (i + 1))
                stats["retries"] += 1
                cur = replace(cur, new_client_order_id=f"{base_id}-p{i + 2}"[:36])
                continue
            if not unknown_order_error(exc):
                raise
            stats["unknown_outcomes"] += 1
            for probe in range(3):
                await asyncio.sleep(0.4 * (probe + 1))
                coid = cur.new_client_order_id
                if found := await client.query_order("main", cur.symbol, orig_client_order_id=coid):
                    stats["resolved_by_query"] += 1
                    return found.client_order_id
                if cur.type != "MARKET":
                    continue
                actual = await _master_abs(client, cur.position_side, cur.symbol)
                if actual >= target if cur.side == Side.BUY else actual <= target:
                    stats["resolved_by_position"] += 1
                    return coid
                if min(before, target) < actual < max(before, target):
                    cur = replace(cur, quantity=abs(target - actual))
                    stats["partial_residuals"] += 1
                    break
            if i == 2:
                raise
            stats["retries"] += 1
            cur = replace(cur, new_client_order_id=f"{base_id}-r{i + 2}"[:36])
    raise RuntimeError("master order retry loop exhausted")


async def cancel_master_order(client: Any, symbol: str, coid: str, stats: dict[str, int]) -> None:
    for i in range(3):
        try:
            await client.cancel_order("main", symbol, orig_client_order_id=coid)
            return
        except AsterError as exc:
            if exc.code == -2011:
                return
            if not unknown_order_error(exc):
                raise
            stats["unknown_outcomes"] += 1
            await asyncio.sleep(0.5 * (i + 1))
            found = await client.query_order("main", symbol, orig_client_order_id=coid)
            if found is None or found.status in {"CANCELED", "EXPIRED", "FILLED"}:
                stats["resolved_by_query"] += 1
                return
            stats["retries"] += 1
    raise RuntimeError(f"could not cancel master order {coid}")


async def wait_until(predicate: Any, timeout: float, desc: str, interval: float = 0.15) -> Any:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if result := await predicate():
            return result
        await asyncio.sleep(interval)
    raise TimeoutError(f"timed out waiting for {desc}")


async def _fetch_state(fr: Any, sym: str) -> tuple[list[Any], list[Any]]:
    return await asyncio.gather(
        fr.client.position_risk(fr.account_id, sym), fr.client.open_orders(fr.account_id, sym)
    )


async def follower_matches(fr: Any, want_open: bool, want_prot: bool | None, symbol: str) -> bool:
    poss, orders = await _fetch_state(fr, symbol)
    if any(p.position_amt != 0 for p in poss) != want_open:
        return False
    if want_prot is None:
        return True
    prot = {"STOP_MARKET", "STOP", "TAKE_PROFIT_MARKET", "TAKE_PROFIT"}
    return any(o.type in prot for o in orders) == want_prot


async def follower_protection_complete(app: Any, symbol: str = SYMBOL) -> bool:
    for fr in app.followers:
        poss, orders = await _fetch_state(fr, symbol)
        for pos in (p for p in poss if p.position_amt != 0):
            stops = [
                o
                for o in orders
                if o.type in {"STOP_MARKET", "STOP"}
                and o.client_order_id.startswith("ct")
                and o.position_side in {pos.position_side, PosSide.BOTH}
            ]
            if len(stops) != 1:
                return False
            s = stops[0]
            if not (
                s.close_position if s.type == "STOP_MARKET" else s.orig_qty == abs(pos.position_amt)
            ):
                return False
    return True


async def classify_journal_health(db: Database) -> dict[str, Any]:
    rows = await db.fetchall(
        "SELECT command_key, account_id, kind, payload, status, last_error, updated_at "
        "FROM execution_commands ORDER BY created_at ASC, command_key ASC"
    )
    counts: dict[str, int] = {}
    entries, in_flight, healed, unhealed = [], [], [], []
    fields = ("command_key", "account_id", "kind", "last_error", "updated_at")
    for r in rows:
        st, sym = str(r["status"]), ""
        counts[st] = counts.get(st, 0) + 1
        with contextlib.suppress(ValueError, TypeError):
            if isinstance(p := json.loads(r["payload"] or ""), dict):
                sym = str(p.get("symbol") or "")
        e = {**{k: str(r[k] or "") for k in fields}, "symbol": sym, "status": st}
        entries.append(e)
        if st in {"PENDING", "SENDING", "SUBMITTED", "UNKNOWN"}:
            in_flight.append(e)
    for i, e in enumerate(entries):
        if e["status"] == "FAILED":
            ok = any(
                c["status"] == "CONFIRMED"
                and c["account_id"] == e["account_id"]
                and c["symbol"] == e["symbol"]
                and c["kind"] in {e["kind"], "MARKET_CLOSE", "CANCEL_ORDER"}
                for c in entries[i + 1 :]
            )
            (healed if ok else unhealed).append(e)
    return {
        "status_counts": counts,
        "in_flight_count": len(in_flight),
        "healed_failure_count": len(healed),
        "unhealed_failure_count": len(unhealed),
        "in_flight": in_flight[:20],
        "healed_failures": healed[:20],
        "unhealed_failures": unhealed[:20],
    }


async def cancel_all(client: Any, aid: str) -> bool:
    orders = await client.open_orders(aid)
    for o in orders:
        with contextlib.suppress(Exception):
            await client.cancel_order(aid, o.symbol, orig_client_order_id=o.client_order_id)
    return bool(orders)


async def flatten_account(client: Any, aid: str, prefix: str) -> None:
    had_orders, had_pos = await cancel_all(client, aid), False
    for idx, pos in enumerate(await client.position_risk(aid)):
        if pos.position_amt == 0:
            continue
        had_pos = True
        coid, amt, ps = (
            f"{prefix}-{idx}-{int(time.time() * 1000)}",
            abs(pos.position_amt),
            pos.position_side,
        )
        req = _cm.order_req(
            pos.symbol,
            _cm.close_side(pos.position_amt),
            "MARKET",
            amt,
            ps,
            coid,
            ps == PosSide.BOTH,
        )
        await client.place_order(aid, req)
    if had_orders or had_pos:
        await cancel_all(client, aid)


async def _real_active_ids(db: Database) -> list[str]:
    rows = await db.fetchall(
        "SELECT id FROM accounts WHERE COALESCE(execution_mode, 'REAL')='REAL' "
        "AND enabled=1 AND (role='master' OR role='follower') ORDER BY id"
    )
    return [str(r["id"]) for r in rows]


async def preflight(cfg: Settings, db_path: Path) -> dict[str, bool]:
    async with _cm.open_aster_client(cfg, db_path, timeout_s=15.0) as (db, _c, _h, client):
        modes: dict[str, bool] = {}
        for aid in await _real_active_ids(db):
            poss, orders = await client.position_risk(aid), await client.open_orders(aid)
            if any(p.position_amt != 0 for p in poss) or orders:
                raise RuntimeError(
                    f"preflight refused: {aid} not flat (pos={len(poss)}, ord={len(orders)})"
                )
            modes[aid] = await client.get_position_mode(aid)
        return modes


async def cleanup_and_audit_standalone(
    cfg: Settings,
    db_path: Path,
    modes: dict[str, bool],
    *,
    shadow_errors: list[str] | None = None,
    shadow_audit: dict[str, Any] | None = None,
) -> tuple[dict[str, Any], dict[str, Any]]:
    errors, audit_rows = list(shadow_errors or []), dict(shadow_audit or {})

    async def _try(tag: str, coro: Any) -> Any:
        try:
            return await coro
        except Exception as exc:
            errors.append(f"{tag}: {exc}")
            return None

    async with _cm.open_aster_client(cfg, db_path, timeout_s=20.0) as (db, _c, _h, client):
        ids = await _real_active_ids(db)
        for aid in (["main"] if "main" in ids else []) + [a for a in ids if a != "main"]:
            await _try(aid, flatten_account(client, aid, "hl-clean"))
            if (wanted := modes.get(aid)) is not None:
                cur = await _try(f"{aid}: restore mode", client.get_position_mode(aid))
                if cur is not None and cur != wanted:
                    await _try(f"{aid}: restore mode", client.set_position_mode(aid, wanted))
            if (
                st := await _try(
                    f"{aid}: final audit", _cm.audit_account_state(client, aid, "REAL")
                )
            ) is not None:
                audit_rows[aid] = st
    return {"errors": errors}, audit_rows


async def audit_app(app: Any) -> dict[str, Any]:
    targets = [("main", app.master_client, "REAL")] + [
        (f.account_id, f.client, f.execution_mode) for f in app.followers
    ]
    return {aid: await _cm.audit_account_state(client, aid, mode) for aid, client, mode in targets}


async def check_final_clean(app: Any, label: str) -> tuple[dict[str, Any], dict[str, Any]]:
    health, audit = await classify_journal_health(app.db), await audit_app(app)
    if health["in_flight_count"] or health["unhealed_failure_count"]:
        raise RuntimeError(
            f"{label} journal dirty: in_flight={health['in_flight_count']}, "
            f"unhealed={health['unhealed_failure_count']}"
        )
    if dirty := {aid: st for aid, st in audit.items() if st["positions"] or st["open_orders"]}:
        raise RuntimeError(f"{label} audit is not flat/order-free: {dirty}")
    return health, audit


async def finalize_campaign(
    cfg: Settings,
    db_path: Path,
    modes: dict[str, bool],
    report_path: Path,
    result: dict[str, Any],
    *,
    shadow_errors: list[str] | None = None,
    shadow_audit: dict[str, Any] | None = None,
) -> None:
    result["cleanup"], result["audit_after_cleanup"] = await cleanup_and_audit_standalone(
        cfg, db_path, modes, shadow_errors=shadow_errors, shadow_audit=shadow_audit
    )
    report_path.parent.mkdir(parents=True, exist_ok=True)
    report_path.write_text(json.dumps(result, indent=2, sort_keys=True), encoding="utf-8")


async def run_campaign_cli(parser: argparse.ArgumentParser, runner: Any) -> int:
    result = await runner(parser.parse_args())
    print(json.dumps(result, indent=2, sort_keys=True))
    return 0 if not result.get("cleanup", {}).get("errors") else 1
