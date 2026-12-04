"""Exchange-outcome recovery primitives and runtime resolution for ambiguous commands."""

from __future__ import annotations

import asyncio
import json
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from decimal import Decimal, InvalidOperation
from enum import StrEnum
from typing import Any

from copytradeaster.aster import trading_api as api
from copytradeaster.aster.models import OrderDTO
from copytradeaster.domain.models import ActionKind, PosSide, Side
from copytradeaster.logging_utils import error_category, get_logger

log = get_logger(__name__)
UNKNOWN_HTTP, UNKNOWN_CODES = api.UNKNOWN_HTTP_STATUSES, api.UNKNOWN_ASTER_CODES
BOOT_QUERY_ATTEMPTS, BOOT_QUERY_BACKOFF_S = 3, 0.05
RECOVERY_QUERY_ATTEMPTS, RECOVERY_QUERY_BACKOFF_S = 3, 0.25
MARKET_KINDS = frozenset({ActionKind.MARKET_OPEN, ActionKind.MARKET_CLOSE})
NO_FILL_TERMINAL_STATUSES = frozenset({"CANCELED", "EXPIRED", "REJECTED"})
_TERMINAL_STATUSES = frozenset({"FILLED", *NO_FILL_TERMINAL_STATUSES})
OrderObserver = Callable[[str, str, str, OrderDTO], Awaitable[None]]
is_unknown_error = api.is_unknown_outcome


def safe_error_category(exc: BaseException) -> str:
    """Persist only a stable code/category; full details stay in local logs."""
    return error_category(exc, separator=":")


async def observe_order(
    observer: OrderObserver | None, account_id: str, key: str, kind: str, order: OrderDTO
) -> None:
    if observer is None:
        return
    try:
        await observer(account_id, key, kind, order)
    except Exception:
        log.warning("history observation failed account_id=%s command_key=%s", account_id, key)


class ResolutionOutcome(StrEnum):
    """Safety verdict for an exchange mutation whose response is ambiguous."""

    FOUND = "FOUND"
    PROVEN_NOT_EXECUTED = "PROVEN_NOT_EXECUTED"
    UNRESOLVED = "UNRESOLVED"


@dataclass(frozen=True, slots=True)
class MarketRecoveryContext:
    """Durable state captured immediately before a MARKET mutation."""

    symbol: str
    position_side: PosSide
    pre_position_amt: Decimal
    expected_delta: Decimal

    def to_json(self) -> str:
        pre, exp = format(self.pre_position_amt, "f"), format(self.expected_delta, "f")
        body = {"symbol": self.symbol, "position_side": self.position_side.value}
        body |= {"pre_position_amt": pre, "expected_delta": exp}
        return json.dumps(body, sort_keys=True, separators=(",", ":"))

    @classmethod
    def from_json(cls, raw: object) -> MarketRecoveryContext | None:
        if not isinstance(raw, str) or not raw:
            return None
        try:
            p = json.loads(raw)
            pre, exp = Decimal(str(p["pre_position_amt"])), Decimal(str(p["expected_delta"]))
            ctx = cls(str(p["symbol"]), PosSide(str(p["position_side"])), pre, exp)
        except (KeyError, TypeError, ValueError, InvalidOperation, json.JSONDecodeError):
            return None
        return ctx if ctx.symbol and pre.is_finite() and exp.is_finite() and exp != 0 else None


@dataclass(frozen=True, slots=True)
class OrderResolution:
    outcome: ResolutionOutcome
    reason: str
    order: object | None = None
    observed_delta: Decimal | None = None


@dataclass(frozen=True, slots=True)
class BootResolutionReport:
    confirmed: int = 0
    failed_not_found: int = 0
    unresolved_query_error: int = 0
    unresolved_without_coid: int = 0
    unresolved_economic: int = 0

    @property
    def unresolved(self) -> int:
        return self.unresolved_query_error + self.unresolved_without_coid + self.unresolved_economic


def order_field(order: object, name: str, default: object = None) -> object:
    return order.get(name, default) if isinstance(order, dict) else getattr(order, name, default)


def _parse_dec(raw: object) -> Decimal | None:
    if raw is None:
        return None
    try:
        return Decimal(str(raw))
    except (InvalidOperation, ValueError, TypeError):
        return None


def resolution_from_order(order: object, source: str, *, market: bool = False) -> OrderResolution:
    status = str(order_field(order, "status", "UNKNOWN")).upper()
    executed = _parse_dec(order_field(order, "executed_qty"))
    if status in NO_FILL_TERMINAL_STATUSES and executed == 0:
        reason = f"{source}:{status}:executed=0"
        return OrderResolution(ResolutionOutcome.PROVEN_NOT_EXECUTED, reason, order)
    if (market or order_field(order, "type") == "MARKET") and status not in _TERMINAL_STATUSES:
        return OrderResolution(ResolutionOutcome.UNRESOLVED, f"{source}:market-{status}", order)
    ex = "unknown" if executed is None else format(executed, "f")
    return OrderResolution(ResolutionOutcome.FOUND, f"{source}:{status}:executed={ex}", order)


def close_fill_proof(action_kind: ActionKind, order: object | None) -> Decimal | None:
    """Only an exchange order's executed quantity can prove an engine close."""
    if action_kind != ActionKind.MARKET_CLOSE or order is None:
        return None
    if str(order_field(order, "status", "UNKNOWN")).upper() not in _TERMINAL_STATUSES:
        return None
    qty = _parse_dec(order_field(order, "executed_qty"))
    return qty if qty is not None and qty.is_finite() and qty >= 0 else None


async def read_position_amount(
    client: Any, account_id: str, symbol: str, position_side: PosSide
) -> Decimal:
    rows = await client.position_risk(account_id, symbol=symbol)
    matches: list[Decimal] = []
    for pos in rows:
        if str(getattr(pos, "symbol", symbol)) != symbol:
            continue
        raw = getattr(pos, "position_side", PosSide.BOTH)
        try:
            side = raw if isinstance(raw, PosSide) else PosSide(str(raw))
        except ValueError:
            continue
        if side == position_side:
            matches.append(Decimal(str(pos.position_amt)))
    if len(set(matches)) > 1:
        raise ValueError("conflicting position rows")
    return matches[0] if matches else Decimal(0)


def _context_matches_payload(ctx: MarketRecoveryContext, payload: dict[str, object]) -> bool:
    try:
        ps = PosSide(str(payload.get("positionSide", PosSide.BOTH.value)))
        qty, side = Decimal(str(payload["quantity"])), Side(str(payload["side"]))
    except (KeyError, InvalidOperation, TypeError, ValueError):
        return False
    exp = qty if side == Side.BUY else -qty
    same_sym = ctx.symbol == str(payload.get("symbol", ""))
    return same_sym and ctx.position_side == ps and ctx.expected_delta == exp


async def _probe_order(
    fn: Any, args: tuple[str, str, str], src: str, is_mkt: bool, i: int | None
) -> tuple[bool, OrderResolution | None, str | None]:
    aid, sym, coid = args
    try:
        order = await fn(aid, sym, orig_client_order_id=coid)
    except Exception as exc:
        cat = safe_error_category(exc)
        label = "current-order" if i is None else f"order-history ({i + 1}/3)"
        log.warning("%s recovery unavailable account_id=%s category=%s", label, aid, cat)
        return False, None, f"history-unavailable:{cat}"
    if order is not None:
        res = resolution_from_order(order, src, market=is_mkt)
        if res.outcome != ResolutionOutcome.PROVEN_NOT_EXECUTED or not is_mkt:
            return True, res, None
    return True, None, None


async def _probe_position(
    client: object, aid: str, ctx: MarketRecoveryContext | None, attempt: int
) -> tuple[bool, OrderResolution | None, str | None]:
    if ctx is None:
        return False, None, "missing-or-invalid-market-context"
    try:
        actual = await read_position_amount(client, aid, ctx.symbol, ctx.position_side)
    except Exception as exc:
        cat = safe_error_category(exc)
        log.warning("position recovery unavailable account_id=%s (%d/3) %s", aid, attempt + 1, cat)
        return False, None, f"position-unavailable:{cat}"
    if (delta := actual - ctx.pre_position_amt) == 0:
        return True, None, None
    exp = ctx.expected_delta
    tag = "position-progress" if delta == exp else "position-inconsistent"
    out = ResolutionOutcome.FOUND if delta == exp else ResolutionOutcome.UNRESOLVED
    reason = f"{tag}:observed={format(delta, 'f')}:expected={format(exp, 'f')}"
    return False, OrderResolution(out, reason, observed_delta=delta), None


async def resolve_exchange_outcome(
    client: Any,
    account_id: str,
    kind: ActionKind,
    payload: dict[str, object],
    coid: str,
    recovery_context: MarketRecoveryContext | None,
    *,
    query_backoff_s: float = RECOVERY_QUERY_BACKOFF_S,
) -> OrderResolution:
    """Resolve one ambiguous send without authorizing a blind mutation."""
    if not (sym := str(payload.get("symbol", ""))):
        return OrderResolution(ResolutionOutcome.UNRESOLVED, "malformed:missing-symbol")
    is_mkt, target = kind in MARKET_KINDS, (account_id, sym, coid)
    ok_ctx = recovery_context is not None and _context_matches_payload(recovery_context, payload)
    ctx = recovery_context if ok_ctx else None
    _, cur_res, _ = await _probe_order(client.query_order, target, "current", is_mkt, None)
    if cur_res is not None:
        return cur_res
    samples, last_reason, fn_h = 0, "history-unavailable", client.query_order_history
    for i in range(RECOVERY_QUERY_ATTEMPTS):
        h_ok, h_res, h_err = await _probe_order(fn_h, target, "history", is_mkt, i)
        if h_res is not None:
            return h_res
        last_reason, pos_ok = h_err or last_reason, not is_mkt
        if is_mkt:
            pos_ok, p_res, p_err = await _probe_position(client, account_id, ctx, i)
            if p_res is not None:
                return p_res
            last_reason = p_err or last_reason
        if h_ok and pos_ok:
            samples, last_reason = samples + 1, "history-absent:position-unchanged"
        if i + 1 < RECOVERY_QUERY_ATTEMPTS:
            await asyncio.sleep(query_backoff_s * (i + 1))
    done = samples == RECOVERY_QUERY_ATTEMPTS
    out = ResolutionOutcome.PROVEN_NOT_EXECUTED if done else ResolutionOutcome.UNRESOLVED
    return OrderResolution(out, last_reason)


async def resolve_adjust_margin_boot(*args: Any, **kwargs: Any) -> str:
    """Resolve an ambiguous ADJUST_MARGIN via isolated collateral delta."""
    from copytradeaster.trading.recovery_boot import resolve_adjust_margin_boot as _impl

    return await _impl(*args, **kwargs)


async def resolve_boot_unknowns(*args: Any, **kwargs: Any) -> BootResolutionReport:
    """Boot-time resolution of every in-flight command: UNKNOWN / SENDING / SUBMITTED."""
    from copytradeaster.trading.recovery_boot import resolve_boot_unknowns as _impl

    return await _impl(*args, **kwargs)
