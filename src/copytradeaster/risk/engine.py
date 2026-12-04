"""Pure risk sizing math: risk-to-stop percentage to step-aligned quantity."""

from __future__ import annotations

from decimal import Decimal

from copytradeaster.domain.models import QtyDecision, RiskPolicy, SkipReason, SymbolFilters

ZERO = Decimal(0)
ONE = Decimal(1)
MARGIN_SAFETY = Decimal("0.8")


def floor_to_step(value: Decimal, step: Decimal) -> Decimal:
    return value if step <= 0 else (value // step) * step


def entry_quantity(
    policy: RiskPolicy,
    equity_available: Decimal,
    expected_entry: Decimal,
    stop_price: Decimal,
    filters: SymbolFilters,
    fee_buffer_pct: Decimal,
    leverage: int | None = None,
) -> QtyDecision:
    if expected_entry == stop_price:
        return QtyDecision(None, SkipReason.NO_STOP)
    qty = post_fill_cap(
        policy, equity_available, expected_entry, stop_price, filters, fee_buffer_pct
    )
    if qty < filters.min_qty:
        return QtyDecision(None, SkipReason.BELOW_MIN_QTY)
    if qty * expected_entry < filters.min_notional:
        return QtyDecision(None, SkipReason.BELOW_MIN_NOTIONAL)
    if qty > filters.market_max_qty:
        qty = floor_to_step(filters.market_max_qty, filters.step_size)
        if qty < filters.min_qty:
            return QtyDecision(None, SkipReason.BELOW_MIN_QTY)
    eff_lev = policy.max_leverage if leverage is None else leverage
    if not margin_check(qty, expected_entry, eff_lev, equity_available):
        return QtyDecision(None, SkipReason.INSUFFICIENT_MARGIN)
    return QtyDecision(qty, None)


def margin_check(qty: Decimal, entry: Decimal, leverage: int, equity_available: Decimal) -> bool:
    return qty * entry / Decimal(leverage) <= equity_available * MARGIN_SAFETY


def post_fill_cap(
    policy: RiskPolicy,
    equity_available: Decimal,
    fill_price: Decimal,
    stop_price: Decimal,
    filters: SymbolFilters,
    fee_buffer_pct: Decimal,
) -> Decimal:
    distance = abs(fill_price - stop_price)
    if distance == 0:
        return ZERO
    return floor_to_step(
        (equity_available * policy.risk_percent) / (distance * (ONE + fee_buffer_pct)),
        filters.step_size,
    )


def scaled_reduce(
    actual_qty: Decimal, master_old_abs: Decimal, master_new_abs: Decimal, filters: SymbolFilters
) -> Decimal:
    if master_old_abs == 0:
        return ZERO
    return floor_to_step(actual_qty * master_new_abs / master_old_abs, filters.step_size)


def deviation_exceeded(expected_entry: Decimal, actual_fill: Decimal, policy: RiskPolicy) -> bool:
    return abs(actual_fill - expected_entry) / expected_entry > policy.max_entry_deviation_pct
