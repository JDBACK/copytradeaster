"""Boot-time fail-closed resolution for in-flight execution commands."""

from __future__ import annotations

import asyncio
import json
from collections.abc import Awaitable, Callable
from typing import Any

from copytradeaster.aster.trading_api import AsterClient, AsterError
from copytradeaster.domain.models import ActionKind, normalize_margin_type
from copytradeaster.logging_utils import get_logger
from copytradeaster.storage.repositories import CommandRepo, OrderLinkRepo
from copytradeaster.trading import recovery as rec

log = get_logger(__name__)


async def _mark(commands: CommandRepo, key: str, status: str, err: str, ret: str) -> str:
    await commands.set_status(key, status, last_error=err)
    return ret


async def _retry_boot_read(
    label: str, key: str, fetch: Callable[[], Awaitable[Any]]
) -> tuple[bool, Any, BaseException | None]:
    last_err: BaseException | None = None
    for i in range(rec.BOOT_QUERY_ATTEMPTS):
        try:
            return True, await fetch(), None
        except (AsterError, TimeoutError, OSError) as exc:
            last_err, cat = exc, rec.safe_error_category(exc)
            log.warning("boot resolve %s read failed for %s (%d/3): %s", label, key, i + 1, cat)
            if i + 1 < rec.BOOT_QUERY_ATTEMPTS:
                await asyncio.sleep(rec.BOOT_QUERY_BACKOFF_S * (i + 1))
    return False, None, last_err


async def _resolve_config_write_boot(
    clients: Callable[[str], AsterClient], commands: CommandRepo, row: Any, kind: ActionKind
) -> str:
    is_lev = kind == ActionKind.SET_LEVERAGE
    label = "leverage" if is_lev else "margin-type"
    key, aid, st = str(row["command_key"]), str(row["account_id"]), str(row["status"])
    try:
        p = json.loads(str(row["payload"]))
        if not (sym := str(p["symbol"])):
            raise ValueError("missing symbol")
        target: Any = int(p["leverage"]) if is_lev else normalize_margin_type(str(p["marginType"]))
        if target is None:
            raise ValueError("invalid margin-type payload")
    except (KeyError, TypeError, ValueError, json.JSONDecodeError):
        err = f"boot: malformed {label} payload"
        return await _mark(commands, key, "UNKNOWN", err, "unresolved")

    ok, rows, exc = await _retry_boot_read(label, key, lambda: clients(aid).position_risk(aid, sym))
    if not ok:
        cat = rec.safe_error_category(exc) if exc is not None else "unknown"
        q_err = f"boot-query-unresolved:{cat if is_lev else 'margin-type'}"
        return await _mark(commands, key, st, q_err, "unresolved")
    if not rows:
        no_rows = "no-leverage-rows-to-confirm" if is_lev else "no-margin-type-rows"
        return await _mark(commands, key, "FAILED", f"boot-resolved:{no_rows}", "not_applied")
    sym_rows = [r for r in rows if r.symbol == sym]
    if is_lev:
        vals = {int(r.leverage) for r in sym_rows if int(r.leverage) > 0}
        obs: Any = vals.pop() if len(vals) == 1 else None
    else:
        raw_vals = {normalize_margin_type(getattr(r, "margin_type", None)) for r in sym_rows}
        obs = raw_vals.pop() if len(raw_vals) == 1 and None not in raw_vals else None
    if obs is None:
        err = f"boot-query-unresolved:ambiguous-{label}"
        return await _mark(commands, key, st, err, "unresolved")
    if obs == target:
        return await _mark(commands, key, "CONFIRMED", f"boot-resolved:{label}={obs}", "confirmed")
    mis = f"leverage-mismatch:{obs}" if is_lev else "margin-type-mismatch"
    return await _mark(commands, key, "FAILED", f"boot-resolved:{mis}", "not_applied")


async def resolve_set_leverage_boot(clients: Any, commands: CommandRepo, row: Any) -> str:
    return await _resolve_config_write_boot(clients, commands, row, ActionKind.SET_LEVERAGE)


async def resolve_set_margin_type_boot(clients: Any, commands: CommandRepo, row: Any) -> str:
    return await _resolve_config_write_boot(clients, commands, row, ActionKind.SET_MARGIN_TYPE)


async def resolve_cancel_boot(clients: Any, commands: CommandRepo, row: Any) -> str:
    """Resolve an ambiguous CANCEL_ORDER via authoritative order status."""
    key, aid, st = str(row["command_key"]), str(row["account_id"]), str(row["status"])
    try:
        p = json.loads(str(row["payload"]))
        sym, orig = str(p["symbol"]), str(p["origClientOrderId"])
        if not sym or not orig:
            raise ValueError("invalid cancel payload")
    except (KeyError, TypeError, ValueError, json.JSONDecodeError):
        return await _mark(commands, key, "UNKNOWN", "boot: malformed cancel payload", "unresolved")
    ok, order, _ = await _retry_boot_read(
        "cancel", key, lambda: clients(aid).query_order(aid, sym, orig_client_order_id=orig)
    )
    if not ok:
        return await _mark(commands, key, st, "boot-query-unresolved:cancel", "unresolved")
    if order is None:
        err = "boot-resolved:cancel-not-found"
        return await _mark(commands, key, "CONFIRMED", err, "confirmed")
    ost = str(rec.order_field(order, "status", "UNKNOWN")).upper()
    if ost in {"CANCELED", "EXPIRED", "FILLED", "REJECTED"}:
        return await _mark(commands, key, "CONFIRMED", f"boot-resolved:cancel-{ost}", "confirmed")
    if ost in {"NEW", "PARTIALLY_FILLED"}:
        err = f"boot-resolved:still-open:{ost}"
        return await _mark(commands, key, "FAILED", err, "not_applied")
    return await _mark(commands, key, st, f"boot-query-unresolved:cancel-{ost}", "unresolved")


_NO_COID_BOOT_RESOLVERS = {
    ActionKind.SET_LEVERAGE: resolve_set_leverage_boot,
    ActionKind.SET_MARGIN_TYPE: resolve_set_margin_type_boot,
    ActionKind.CANCEL_ORDER: resolve_cancel_boot,
}


async def resolve_boot_unknowns(
    clients: Callable[[str], AsterClient],
    commands: CommandRepo,
    links: OrderLinkRepo | None = None,
    *,
    only_account: str | None = None,
    order_observer: rec.OrderObserver | None = None,
    query_backoff_s: float = rec.RECOVERY_QUERY_BACKOFF_S,
) -> rec.BootResolutionReport:
    """Resolve every in-flight command row (UNKNOWN / SENDING / SUBMITTED) fail-closed."""
    scoped = only_account is not None and isinstance(commands, CommandRepo)
    rows = await (commands.in_flight(only_account) if scoped else commands.in_flight())
    confirmed = failed_not_found = query_err = no_coid = economic = 0
    for row in rows:
        if only_account is not None and row["account_id"] != only_account:
            continue
        key, aid, st = str(row["command_key"]), str(row["account_id"]), str(row["status"])
        coid = row["client_order_id"]
        try:
            payload, kind = json.loads(str(row["payload"])), ActionKind(str(row["kind"]))
        except (TypeError, ValueError, json.JSONDecodeError):
            await commands.set_status(key, st, last_error="boot-resolution:malformed-command")
            economic += 1
            continue
        if not coid:
            if (resolver := _NO_COID_BOOT_RESOLVERS.get(kind)) is not None:
                out = await resolver(clients, commands, row)
                if out == "confirmed":
                    confirmed += 1
                elif out == "not_applied":
                    failed_not_found += 1
                else:
                    query_err += 1
            else:
                await commands.set_status(key, "UNKNOWN", last_error="boot: no coid to resolve")
                no_coid += 1
            continue
        ctx = rec.MarketRecoveryContext.from_json(row["recovery_context"])
        res = await rec.resolve_exchange_outcome(
            clients(aid), aid, kind, payload, str(coid), ctx, query_backoff_s=query_backoff_s
        )
        if res.order is not None:
            await rec.observe_order(order_observer, aid, key, str(row["kind"]), res.order)
        if res.outcome == rec.ResolutionOutcome.FOUND:
            qty, err = rec.close_fill_proof(kind, res.order), f"boot-resolved:{res.reason}"
            await commands.set_status(
                key, "CONFIRMED", client_order_id=str(coid), last_error=err, executed_qty=qty
            )
            if links is not None:
                tid = int(row["trade_id"]) if row["trade_id"] is not None else None
                await links.add(tid, aid, str(row["kind"]), str(coid), master_coid=None)
            confirmed += 1
        elif res.outcome == rec.ResolutionOutcome.PROVEN_NOT_EXECUTED:
            err = f"boot-proven-not-executed:{res.reason}"
            await commands.set_status(key, "FAILED", last_error=err)
            failed_not_found += 1
        else:
            err = f"boot-resolution-unresolved:{res.reason}"
            await commands.set_status(key, st, last_error=err)
            if "unavailable" in res.reason:
                query_err += 1
            else:
                economic += 1
    return rec.BootResolutionReport(confirmed, failed_not_found, query_err, no_coid, economic)
