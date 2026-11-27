"""Boot and runtime exchange-outcome recovery for durable execution commands.

Crash windows and transport timeouts leave journal rows in ``SENDING``,
``UNKNOWN``, or ``SUBMITTED``.  This module resolves those rows against
authoritative exchange reads using a three-state safety verdict:

- ``FOUND``: exchange order or exact position delta proves execution -> ``CONFIRMED``;
- ``PROVEN_NOT_EXECUTED``: multiple order-history samples + unchanged position
  prove absence -> ``FAILED`` (safe for reconciliation to re-issue);
- ``UNRESOLVED``: any read error, missing context, or partial/inconsistent
  position change stays in-flight (fail-closed).
"""

from __future__ import annotations

import asyncio
import json
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from decimal import Decimal, InvalidOperation
from enum import StrEnum
from typing import Any

from copytradeaster.aster.models import OrderDTO
from copytradeaster.aster.trading_api import AsterClient, AsterError
from copytradeaster.domain.models import (
    ActionKind,
    PosSide,
    Side,
    normalize_margin_type,
)
from copytradeaster.logging_utils import error_category, get_logger
from copytradeaster.storage.repositories import CommandRepo, OrderLinkRepo

log = get_logger(__name__)

UNKNOWN_HTTP = {503}
UNKNOWN_CODES = {-1000, -1006, -1007}
BOOT_QUERY_ATTEMPTS = 3
BOOT_QUERY_BACKOFF_S = 0.05
RECOVERY_QUERY_ATTEMPTS = 3
RECOVERY_QUERY_BACKOFF_S = 0.25
MARKET_KINDS = frozenset({ActionKind.MARKET_OPEN, ActionKind.MARKET_CLOSE})
NO_FILL_TERMINAL_STATUSES = frozenset({"CANCELED", "EXPIRED", "REJECTED"})

OrderObserver = Callable[[str, str, str, OrderDTO], Awaitable[None]]


def safe_error_category(exc: BaseException) -> str:
    """Persist only a stable code/category; full details stay in local logs."""
    return error_category(exc, separator=":")


async def observe_order(
    observer: OrderObserver | None,
    account_id: str,
    key: str,
    kind: str,
    order: OrderDTO,
) -> None:
    if observer is None:
        return
    try:
        await observer(account_id, key, kind, order)
    except Exception:
        # Read-model failure must not turn a confirmed trade into a retry.
        log.warning("history observation failed account_id=%s command_key=%s", account_id, key)


def is_unknown_error(exc: AsterError) -> bool:
    """Classify transport/gateway timeout variants as outcome-unknown."""
    if exc.code in UNKNOWN_CODES or exc.http_status in UNKNOWN_HTTP | {504}:
        return True
    message = exc.msg.lower()
    return exc.code == 0 and ("timeout" in message or "timed out" in message)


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
        return json.dumps(
            {
                "symbol": self.symbol,
                "position_side": self.position_side.value,
                "pre_position_amt": format(self.pre_position_amt, "f"),
                "expected_delta": format(self.expected_delta, "f"),
            },
            sort_keys=True,
            separators=(",", ":"),
        )

    @classmethod
    def from_json(cls, raw: object) -> MarketRecoveryContext | None:
        if not isinstance(raw, str) or not raw:
            return None
        try:
            payload = json.loads(raw)
            context = cls(
                symbol=str(payload["symbol"]),
                position_side=PosSide(str(payload["position_side"])),
                pre_position_amt=Decimal(str(payload["pre_position_amt"])),
                expected_delta=Decimal(str(payload["expected_delta"])),
            )
        except (KeyError, TypeError, ValueError, InvalidOperation, json.JSONDecodeError):
            return None
        if (
            not context.symbol
            or not context.pre_position_amt.is_finite()
            or not context.expected_delta.is_finite()
            or context.expected_delta == 0
        ):
            return None
        return context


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
    if isinstance(order, dict):
        return order.get(name, default)
    return getattr(order, name, default)


def resolution_from_order(order: object, source: str, *, market: bool = False) -> OrderResolution:
    status = str(order_field(order, "status", "UNKNOWN")).upper()
    raw_executed = order_field(order, "executed_qty")
    executed: Decimal | None = None
    if raw_executed is not None:
        try:
            executed = Decimal(str(raw_executed))
        except (InvalidOperation, ValueError, TypeError):
            executed = None
    if status in NO_FILL_TERMINAL_STATUSES and executed == 0:
        return OrderResolution(
            ResolutionOutcome.PROVEN_NOT_EXECUTED,
            f"{source}:{status}:executed=0",
            order=order,
        )
    if (market or order_field(order, "type") == "MARKET") and status not in {
        "FILLED",
        *NO_FILL_TERMINAL_STATUSES,
    }:
        return OrderResolution(
            ResolutionOutcome.UNRESOLVED, f"{source}:market-{status}", order=order
        )
    executed_text = "unknown" if executed is None else format(executed, "f")
    return OrderResolution(
        ResolutionOutcome.FOUND,
        f"{source}:{status}:executed={executed_text}",
        order=order,
    )


def close_fill_proof(action_kind: ActionKind, order: object | None) -> Decimal | None:
    """Only an exchange order's executed quantity can prove an engine close.

    A position delta without order provenance may be a concurrent manual close;
    the requested payload quantity and an already-flat -2022 are never proof.
    """
    if action_kind != ActionKind.MARKET_CLOSE or order is None:
        return None
    status = str(order_field(order, "status", "UNKNOWN")).upper()
    if status not in {"FILLED", *NO_FILL_TERMINAL_STATUSES}:
        return None
    try:
        qty = Decimal(str(order_field(order, "executed_qty")))
    except (InvalidOperation, ValueError, TypeError):
        return None
    return qty if qty.is_finite() and qty >= 0 else None


async def read_position_amount(
    client: object,
    account_id: str,
    symbol: str,
    position_side: PosSide,
) -> Decimal:
    rows = await client.position_risk(account_id, symbol=symbol)  # type: ignore[attr-defined]
    matches: list[Decimal] = []
    for position in rows:
        if str(getattr(position, "symbol", symbol)) != symbol:
            continue
        raw_side = getattr(position, "position_side", PosSide.BOTH)
        try:
            side = raw_side if isinstance(raw_side, PosSide) else PosSide(str(raw_side))
        except ValueError:
            continue
        if side != position_side:
            continue
        matches.append(Decimal(str(position.position_amt)))
    if not matches:
        return Decimal(0)
    if len(set(matches)) != 1:
        raise ValueError("conflicting position rows")
    return matches[0]


def _context_matches_payload(
    context: MarketRecoveryContext,
    payload: dict[str, object],
) -> bool:
    raw_side = payload.get("positionSide", PosSide.BOTH.value)
    try:
        position_side = PosSide(str(raw_side))
        quantity = Decimal(str(payload["quantity"]))
        side = Side(str(payload["side"]))
    except (KeyError, InvalidOperation, TypeError, ValueError):
        return False
    expected_delta = quantity if side == Side.BUY else -quantity
    return (
        context.symbol == str(payload.get("symbol", ""))
        and context.position_side == position_side
        and context.expected_delta == expected_delta
    )


async def resolve_exchange_outcome(
    client: object,
    account_id: str,
    kind: ActionKind,
    payload: dict[str, object],
    coid: str,
    recovery_context: MarketRecoveryContext | None,
    *,
    query_backoff_s: float = RECOVERY_QUERY_BACKOFF_S,
) -> OrderResolution:
    """Resolve one ambiguous send without authorizing a blind mutation."""
    symbol = str(payload.get("symbol", ""))
    if not symbol:
        return OrderResolution(ResolutionOutcome.UNRESOLVED, "malformed:missing-symbol")
    is_market = kind in MARKET_KINDS
    valid_context = (
        recovery_context
        if recovery_context is not None and _context_matches_payload(recovery_context, payload)
        else None
    )

    try:
        order = await client.query_order(  # type: ignore[attr-defined]
            account_id, symbol, orig_client_order_id=coid
        )
    except Exception as exc:  # noqa: BLE001 - adapters/fakes share this boundary
        log.warning(
            "current-order recovery unavailable account_id=%s category=%s",
            account_id,
            safe_error_category(exc),
        )
    else:
        if order is not None:
            order_resolution = resolution_from_order(order, "current", market=is_market)
            if order_resolution.outcome != ResolutionOutcome.PROVEN_NOT_EXECUTED or not is_market:
                return order_resolution

    complete_absence_samples = 0
    last_reason = "history-unavailable"
    for attempt in range(RECOVERY_QUERY_ATTEMPTS):
        history_read = False
        try:
            order = await client.query_order_history(  # type: ignore[attr-defined]
                account_id, symbol, orig_client_order_id=coid
            )
            history_read = True
        except Exception as exc:  # noqa: BLE001 - fail closed on any adapter failure
            last_reason = f"history-unavailable:{safe_error_category(exc)}"
            log.warning(
                "order-history recovery unavailable account_id=%s attempt=%d/%d category=%s",
                account_id,
                attempt + 1,
                RECOVERY_QUERY_ATTEMPTS,
                safe_error_category(exc),
            )
        else:
            if order is not None:
                order_resolution = resolution_from_order(order, "history", market=is_market)
                if (
                    order_resolution.outcome != ResolutionOutcome.PROVEN_NOT_EXECUTED
                    or not is_market
                ):
                    return order_resolution

        position_unchanged = not is_market
        if is_market:
            if valid_context is None:
                last_reason = "missing-or-invalid-market-context"
                position_unchanged = False
            else:
                try:
                    actual = await read_position_amount(
                        client,
                        account_id,
                        valid_context.symbol,
                        valid_context.position_side,
                    )
                except Exception as exc:  # noqa: BLE001 - unreadable state is ambiguous
                    last_reason = f"position-unavailable:{safe_error_category(exc)}"
                    log.warning(
                        "position recovery unavailable account_id=%s attempt=%d/%d category=%s",
                        account_id,
                        attempt + 1,
                        RECOVERY_QUERY_ATTEMPTS,
                        safe_error_category(exc),
                    )
                    position_unchanged = False
                else:
                    observed_delta = actual - valid_context.pre_position_amt
                    if observed_delta != 0:
                        expected = valid_context.expected_delta
                        if observed_delta == expected:
                            return OrderResolution(
                                ResolutionOutcome.FOUND,
                                "position-progress:"
                                f"observed={format(observed_delta, 'f')}:"
                                f"expected={format(expected, 'f')}",
                                observed_delta=observed_delta,
                            )
                        return OrderResolution(
                            ResolutionOutcome.UNRESOLVED,
                            "position-inconsistent:"
                            f"observed={format(observed_delta, 'f')}:"
                            f"expected={format(expected, 'f')}",
                            observed_delta=observed_delta,
                        )
                    position_unchanged = True

        if history_read and position_unchanged:
            complete_absence_samples += 1
            last_reason = "history-absent:position-unchanged"
        if attempt + 1 < RECOVERY_QUERY_ATTEMPTS:
            await asyncio.sleep(query_backoff_s * (attempt + 1))

    if complete_absence_samples == RECOVERY_QUERY_ATTEMPTS:
        return OrderResolution(ResolutionOutcome.PROVEN_NOT_EXECUTED, last_reason)
    return OrderResolution(ResolutionOutcome.UNRESOLVED, last_reason)


@dataclass(frozen=True, slots=True)
class _ConfigWriteSpec:
    label: str
    parse_target: Callable[[dict[str, Any]], Any]
    extract_observed: Callable[[list[Any], str], Any | None]
    no_rows_reason: str
    ambiguous_reason: str
    format_confirmed: Callable[[Any], str]
    format_mismatch: Callable[[Any], str]
    format_query_error: Callable[[BaseException | None], str]


def _parse_leverage_target(payload: dict[str, Any]) -> int:
    return int(payload["leverage"])


def _extract_leverage(rows: list[Any], symbol: str) -> int | None:
    values = {int(r.leverage) for r in rows if r.symbol == symbol and int(r.leverage) > 0}
    return values.pop() if len(values) == 1 else None


def _parse_margin_type_target(payload: dict[str, Any]) -> str:
    target = normalize_margin_type(str(payload["marginType"]))
    if target is None:
        raise ValueError("invalid margin-type payload")
    return target


def _extract_margin_type(rows: list[Any], symbol: str) -> str | None:
    observed = {
        normalize_margin_type(getattr(item, "margin_type", None))
        for item in rows
        if item.symbol == symbol
    }
    if len(observed) != 1 or None in observed:
        return None
    return observed.pop()


_CONFIG_WRITE_SPECS: dict[ActionKind, _ConfigWriteSpec] = {
    ActionKind.SET_LEVERAGE: _ConfigWriteSpec(
        label="leverage",
        parse_target=_parse_leverage_target,
        extract_observed=_extract_leverage,
        no_rows_reason="boot-resolved:no-leverage-rows-to-confirm",
        ambiguous_reason="boot-query-unresolved:ambiguous-leverage",
        format_confirmed=lambda observed: f"boot-resolved:leverage={observed}",
        format_mismatch=lambda observed: f"boot-resolved:leverage-mismatch:{observed}",
        format_query_error=lambda exc: (
            f"boot-query-unresolved:{safe_error_category(exc) if exc is not None else 'unknown'}"
        ),
    ),
    ActionKind.SET_MARGIN_TYPE: _ConfigWriteSpec(
        label="margin-type",
        parse_target=_parse_margin_type_target,
        extract_observed=_extract_margin_type,
        no_rows_reason="boot-resolved:no-margin-type-rows",
        ambiguous_reason="boot-query-unresolved:ambiguous-margin-type",
        format_confirmed=lambda observed: f"boot-resolved:margin-type={observed}",
        format_mismatch=lambda _observed: "boot-resolved:margin-type-mismatch",
        format_query_error=lambda _exc: "boot-query-unresolved:margin-type",
    ),
}


async def _resolve_config_write_boot(
    clients: Callable[[str], AsterClient],
    commands: CommandRepo,
    row: Any,
    spec: _ConfigWriteSpec,
) -> str:
    """Resolve a no-coid config write (SET_LEVERAGE / SET_MARGIN_TYPE) via positionRisk."""
    key = str(row["command_key"])
    account_id = str(row["account_id"])
    try:
        payload = json.loads(str(row["payload"]))
        symbol = str(payload["symbol"])
        if not symbol:
            raise ValueError("missing symbol")
        target = spec.parse_target(payload)
    except (KeyError, TypeError, ValueError, json.JSONDecodeError):
        await commands.set_status(
            key, "UNKNOWN", last_error=f"boot: malformed {spec.label} payload"
        )
        return "unresolved"

    last_error: BaseException | None = None
    rows: list[Any] = []
    for attempt in range(BOOT_QUERY_ATTEMPTS):
        try:
            rows = await clients(account_id).position_risk(account_id, symbol)
            break
        except (AsterError, TimeoutError, OSError) as exc:
            last_error = exc
            log.warning(
                "boot resolve %s read failed for %s (%d/%d): %s",
                spec.label,
                key,
                attempt + 1,
                BOOT_QUERY_ATTEMPTS,
                safe_error_category(exc),
            )
            if attempt + 1 < BOOT_QUERY_ATTEMPTS:
                await asyncio.sleep(BOOT_QUERY_BACKOFF_S * (attempt + 1))
    else:
        await commands.set_status(
            key, str(row["status"]), last_error=spec.format_query_error(last_error)
        )
        return "unresolved"

    if not rows:
        await commands.set_status(key, "FAILED", last_error=spec.no_rows_reason)
        return "not_applied"
    observed = spec.extract_observed(rows, symbol)
    if observed is None:
        await commands.set_status(key, str(row["status"]), last_error=spec.ambiguous_reason)
        return "unresolved"
    if observed == target:
        await commands.set_status(key, "CONFIRMED", last_error=spec.format_confirmed(observed))
        return "confirmed"
    await commands.set_status(key, "FAILED", last_error=spec.format_mismatch(observed))
    return "not_applied"


async def resolve_set_leverage_boot(
    clients: Callable[[str], AsterClient],
    commands: CommandRepo,
    row: Any,
) -> str:
    return await _resolve_config_write_boot(
        clients, commands, row, _CONFIG_WRITE_SPECS[ActionKind.SET_LEVERAGE]
    )


async def resolve_set_margin_type_boot(
    clients: Callable[[str], AsterClient],
    commands: CommandRepo,
    row: Any,
) -> str:
    return await _resolve_config_write_boot(
        clients, commands, row, _CONFIG_WRITE_SPECS[ActionKind.SET_MARGIN_TYPE]
    )


async def resolve_cancel_boot(
    clients: Callable[[str], AsterClient],
    commands: CommandRepo,
    row: Any,
) -> str:
    """Resolve an ambiguous CANCEL_ORDER via authoritative order status."""
    key = str(row["command_key"])
    account_id = str(row["account_id"])
    try:
        payload = json.loads(str(row["payload"]))
        symbol = str(payload["symbol"])
        orig_coid = str(payload["origClientOrderId"])
        if not symbol or not orig_coid:
            raise ValueError("invalid cancel payload")
    except (KeyError, TypeError, ValueError, json.JSONDecodeError):
        await commands.set_status(key, "UNKNOWN", last_error="boot: malformed cancel payload")
        return "unresolved"

    order = None
    for attempt in range(BOOT_QUERY_ATTEMPTS):
        try:
            order = await clients(account_id).query_order(
                account_id, symbol, orig_client_order_id=orig_coid
            )
            break
        except (AsterError, TimeoutError, OSError) as exc:
            log.warning(
                "boot resolve cancel read failed for %s (%d/%d): %s",
                key,
                attempt + 1,
                BOOT_QUERY_ATTEMPTS,
                safe_error_category(exc),
            )
            if attempt + 1 < BOOT_QUERY_ATTEMPTS:
                await asyncio.sleep(BOOT_QUERY_BACKOFF_S * (attempt + 1))
    else:
        await commands.set_status(
            key, str(row["status"]), last_error="boot-query-unresolved:cancel"
        )
        return "unresolved"

    if order is None:
        await commands.set_status(key, "CONFIRMED", last_error="boot-resolved:cancel-not-found")
        return "confirmed"
    status = str(order_field(order, "status", "UNKNOWN")).upper()
    if status in {"CANCELED", "EXPIRED", "FILLED", "REJECTED"}:
        await commands.set_status(key, "CONFIRMED", last_error=f"boot-resolved:cancel-{status}")
        return "confirmed"
    if status in {"NEW", "PARTIALLY_FILLED"}:
        await commands.set_status(key, "FAILED", last_error=f"boot-resolved:still-open:{status}")
        return "not_applied"
    await commands.set_status(
        key, str(row["status"]), last_error=f"boot-query-unresolved:cancel-{status}"
    )
    return "unresolved"


async def resolve_adjust_margin_boot(
    clients: Callable[[str], AsterClient],
    commands: CommandRepo,
    row: Any,
) -> str:
    """Resolve an ambiguous ADJUST_MARGIN via isolatedMargin delta vs pre-send context."""
    key = str(row["command_key"])
    account_id = str(row["account_id"])
    try:
        payload = json.loads(str(row["payload"]))
        symbol = str(payload["symbol"])
        amount = Decimal(str(payload["amount"]))
        if not symbol or not amount.is_finite() or amount <= 0:
            raise ValueError("invalid adjust-margin payload")
        pos_side = PosSide(str(payload.get("positionSide", PosSide.BOTH.value)))
    except (KeyError, TypeError, ValueError, InvalidOperation, json.JSONDecodeError):
        await commands.set_status(
            key, "UNKNOWN", last_error="boot: malformed adjust-margin payload"
        )
        return "unresolved"

    raw_ctx = row["recovery_context"]
    pre_margin: Decimal | None = None
    expected_delta: Decimal | None = None
    if isinstance(raw_ctx, str) and raw_ctx:
        try:
            ctx_data = json.loads(raw_ctx)
            pre_margin = Decimal(str(ctx_data["pre_isolated_margin"]))
            expected_delta = Decimal(str(ctx_data["expected_delta"]))
        except (KeyError, TypeError, ValueError, InvalidOperation, json.JSONDecodeError):
            pre_margin = None
            expected_delta = None

    rows: list[Any] = []
    for attempt in range(BOOT_QUERY_ATTEMPTS):
        try:
            rows = await clients(account_id).position_risk(account_id, symbol)
            break
        except (AsterError, TimeoutError, OSError) as exc:
            log.warning(
                "boot resolve adjust-margin read failed for %s (%d/%d): %s",
                key,
                attempt + 1,
                BOOT_QUERY_ATTEMPTS,
                safe_error_category(exc),
            )
            if attempt + 1 < BOOT_QUERY_ATTEMPTS:
                await asyncio.sleep(BOOT_QUERY_BACKOFF_S * (attempt + 1))
    else:
        await commands.set_status(
            key, str(row["status"]), last_error="boot-query-unresolved:adjust-margin"
        )
        return "unresolved"

    matched = [
        r
        for r in rows
        if str(getattr(r, "symbol", symbol)) == symbol
        and getattr(r, "position_side", PosSide.BOTH) == pos_side
    ]
    if not matched or all(Decimal(str(r.position_amt)) == 0 for r in matched):
        await commands.set_status(
            key, "FAILED", last_error="boot-resolved:adjust-margin-position-flat"
        )
        return "not_applied"
    current_raw = getattr(matched[0], "isolated_margin", None)
    if current_raw is None or pre_margin is None or expected_delta is None:
        await commands.set_status(
            key, str(row["status"]), last_error="boot-query-unresolved:adjust-margin-context"
        )
        return "unresolved"
    current_margin = Decimal(str(current_raw))
    observed_delta = current_margin - pre_margin
    tolerance = Decimal("0.02")
    if (expected_delta > 0 and observed_delta >= expected_delta - tolerance) or (
        expected_delta < 0 and observed_delta <= expected_delta + tolerance
    ):
        await commands.set_status(
            key,
            "CONFIRMED",
            last_error=f"boot-resolved:adjust-margin-delta={format(observed_delta, 'f')}",
        )
        return "confirmed"
    if abs(observed_delta) <= tolerance:
        await commands.set_status(
            key, "FAILED", last_error="boot-resolved:adjust-margin-not-applied"
        )
        return "not_applied"
    await commands.set_status(
        key,
        str(row["status"]),
        last_error=f"boot-query-unresolved:adjust-margin-delta={format(observed_delta, 'f')}",
    )
    return "unresolved"


_NO_COID_BOOT_RESOLVERS: dict[
    ActionKind, Callable[[Callable[[str], AsterClient], CommandRepo, Any], Awaitable[str]]
] = {
    ActionKind.SET_LEVERAGE: resolve_set_leverage_boot,
    ActionKind.SET_MARGIN_TYPE: resolve_set_margin_type_boot,
    ActionKind.ADJUST_MARGIN: resolve_adjust_margin_boot,
    ActionKind.CANCEL_ORDER: resolve_cancel_boot,
}


async def resolve_boot_unknowns(
    clients: Callable[[str], AsterClient],
    commands: CommandRepo,
    links: OrderLinkRepo | None = None,
    *,
    only_account: str | None = None,
    order_observer: OrderObserver | None = None,
    query_backoff_s: float = RECOVERY_QUERY_BACKOFF_S,
) -> BootResolutionReport:
    """Boot-time resolution of every in-flight command: UNKNOWN / SENDING / SUBMITTED."""
    if only_account is not None and isinstance(commands, CommandRepo):
        rows = await commands.in_flight(only_account)
    else:
        rows = await commands.in_flight()
    confirmed = 0
    failed_not_found = 0
    unresolved_query_error = 0
    unresolved_without_coid = 0
    unresolved_economic = 0
    for row in rows:
        if only_account is not None and row["account_id"] != only_account:
            continue
        key = str(row["command_key"])
        account_id = str(row["account_id"])
        coid = row["client_order_id"]
        try:
            payload = json.loads(str(row["payload"]))
            kind = ActionKind(str(row["kind"]))
        except (TypeError, ValueError, json.JSONDecodeError):
            await commands.set_status(
                key, str(row["status"]), last_error="boot-resolution:malformed-command"
            )
            unresolved_economic += 1
            continue
        if not coid:
            no_coid_resolver = _NO_COID_BOOT_RESOLVERS.get(kind)
            if no_coid_resolver is not None:
                outcome = await no_coid_resolver(clients, commands, row)
                if outcome == "confirmed":
                    confirmed += 1
                elif outcome == "not_applied":
                    failed_not_found += 1
                else:
                    unresolved_query_error += 1
                continue
            await commands.set_status(key, "UNKNOWN", last_error="boot: no coid to resolve")
            unresolved_without_coid += 1
            continue

        context = MarketRecoveryContext.from_json(row["recovery_context"])
        resolution = await resolve_exchange_outcome(
            clients(account_id),
            account_id,
            kind,
            payload,
            str(coid),
            context,
            query_backoff_s=query_backoff_s,
        )
        if resolution.order is not None:
            await observe_order(
                order_observer,
                account_id,
                key,
                str(row["kind"]),
                resolution.order,
            )
        if resolution.outcome == ResolutionOutcome.FOUND:
            await commands.set_status(
                key,
                "CONFIRMED",
                client_order_id=str(coid),
                last_error=f"boot-resolved:{resolution.reason}",
                executed_qty=close_fill_proof(kind, resolution.order),
            )
            if links is not None:
                trade_id = row["trade_id"]
                await links.add(
                    int(trade_id) if trade_id is not None else None,
                    account_id,
                    str(row["kind"]),
                    str(coid),
                    master_coid=None,
                )
            confirmed += 1
        elif resolution.outcome == ResolutionOutcome.PROVEN_NOT_EXECUTED:
            await commands.set_status(
                key,
                "FAILED",
                last_error=f"boot-proven-not-executed:{resolution.reason}",
            )
            failed_not_found += 1
        else:
            await commands.set_status(
                key,
                str(row["status"]),
                last_error=f"boot-resolution-unresolved:{resolution.reason}",
            )
            if "unavailable" in resolution.reason:
                unresolved_query_error += 1
            else:
                unresolved_economic += 1
    return BootResolutionReport(
        confirmed=confirmed,
        failed_not_found=failed_not_found,
        unresolved_query_error=unresolved_query_error,
        unresolved_without_coid=unresolved_without_coid,
        unresolved_economic=unresolved_economic,
    )


__all__ = [
    "BOOT_QUERY_ATTEMPTS",
    "BOOT_QUERY_BACKOFF_S",
    "BootResolutionReport",
    "MARKET_KINDS",
    "MarketRecoveryContext",
    "NO_FILL_TERMINAL_STATUSES",
    "OrderObserver",
    "OrderResolution",
    "RECOVERY_QUERY_ATTEMPTS",
    "RECOVERY_QUERY_BACKOFF_S",
    "ResolutionOutcome",
    "UNKNOWN_CODES",
    "UNKNOWN_HTTP",
    "close_fill_proof",
    "is_unknown_error",
    "observe_order",
    "order_field",
    "read_position_amount",
    "resolution_from_order",
    "resolve_adjust_margin_boot",
    "resolve_boot_unknowns",
    "resolve_cancel_boot",
    "resolve_exchange_outcome",
    "resolve_set_leverage_boot",
    "resolve_set_margin_type_boot",
    "safe_error_category",
]
