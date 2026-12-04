"""Pure risk sizing math: risk-to-stop percentage to step-aligned quantity."""

from __future__ import annotations

from decimal import Decimal

from copytradeaster.domain.models import QtyDecision, RiskPolicy, SkipReason, SymbolFilters

ZERO = Decimal(0)
ONE = Decimal(1)
MARGIN_SAFETY = Decimal("0.8")
DEFAULT_DEPOSIT_SHARE_MARGIN_CAP = Decimal("0.95")


def floor_to_step(value: Decimal, step: Decimal) -> Decimal:
    return value if step <= 0 else (value // step) * step


def effective_deposit_share_leverage(
    desired_leverage: int,
    *,
    venue_max_leverage: int | None = None,
    operator_max_leverage: int | None = None,
) -> int:
    """Clamp leader leverage to AsterDex venue/operator limits while keeping >= 1x."""
    lev = max(1, int(desired_leverage))
    if venue_max_leverage is not None and venue_max_leverage > 0:
        lev = min(lev, int(venue_max_leverage))
    if operator_max_leverage is not None and operator_max_leverage > 0:
        lev = min(lev, int(operator_max_leverage))
    return max(1, lev)


def deposit_share_quantity(
    follower_equity_usdt: Decimal,
    follower_available_usdt: Decimal,
    deposit_share: Decimal,
    reference_price: Decimal,
    desired_leverage: int,
    filters: SymbolFilters,
    *,
    venue_max_leverage: int | None = None,
    operator_max_leverage: int | None = None,
    margin_cap: Decimal = DEFAULT_DEPOSIT_SHARE_MARGIN_CAP,
    existing_margin_usdt: Decimal = ZERO,
) -> QtyDecision:
    """Size a position 1:1 by leader Deposit Share off follower total equity."""
    vals = (
        follower_equity_usdt,
        follower_available_usdt,
        deposit_share,
        reference_price,
        margin_cap,
        existing_margin_usdt,
    )
    if any(not v.is_finite() for v in vals) or follower_equity_usdt <= ZERO or margin_cap <= ZERO:
        return QtyDecision(None, SkipReason.INSUFFICIENT_MARGIN)
    if deposit_share <= ZERO or reference_price <= ZERO or desired_leverage <= 0:
        return QtyDecision(None, SkipReason.BELOW_MIN_QTY)
    existing = max(ZERO, existing_margin_usdt)
    target_margin = follower_equity_usdt * deposit_share
    capped = min(target_margin, existing + max(ZERO, follower_available_usdt * margin_cap))
    if capped <= ZERO:
        return QtyDecision(None, SkipReason.INSUFFICIENT_MARGIN)
    lev = effective_deposit_share_leverage(
        desired_leverage,
        venue_max_leverage=venue_max_leverage,
        operator_max_leverage=operator_max_leverage,
    )
    qty = floor_to_step((capped * Decimal(lev)) / reference_price, filters.step_size)
    short_margin = capped < target_margin and existing == ZERO
    if qty < filters.min_qty:
        return QtyDecision(
            None, SkipReason.INSUFFICIENT_MARGIN if short_margin else SkipReason.BELOW_MIN_QTY
        )
    if qty * reference_price < filters.min_notional:
        return QtyDecision(
            None, SkipReason.INSUFFICIENT_MARGIN if short_margin else SkipReason.BELOW_MIN_NOTIONAL
        )
    if filters.market_max_qty > ZERO and qty > filters.market_max_qty:
        qty = floor_to_step(filters.market_max_qty, filters.step_size)
        if qty < filters.min_qty:
            return QtyDecision(None, SkipReason.BELOW_MIN_QTY)
        if qty * reference_price < filters.min_notional:
            return QtyDecision(None, SkipReason.BELOW_MIN_NOTIONAL)
    return QtyDecision(qty, None)


def deposit_share_scale_in_delta(
    follower_equity_usdt: Decimal,
    follower_available_usdt: Decimal,
    deposit_share: Decimal,
    reference_price: Decimal,
    desired_leverage: int,
    filters: SymbolFilters,
    *,
    current_qty_abs: Decimal,
    existing_collateral_usdt: Decimal,
    venue_max_leverage: int | None = None,
    operator_max_leverage: int | None = None,
    margin_cap: Decimal = DEFAULT_DEPOSIT_SHARE_MARGIN_CAP,
) -> QtyDecision:
    """Compute strictly-incremental scale-in quantity from incremental margin only."""
    vals = (
        follower_equity_usdt,
        follower_available_usdt,
        deposit_share,
        reference_price,
        margin_cap,
        current_qty_abs,
        existing_collateral_usdt,
    )
    if any(not v.is_finite() for v in vals) or follower_equity_usdt <= ZERO or margin_cap <= ZERO:
        return QtyDecision(None, SkipReason.INSUFFICIENT_MARGIN)
    if deposit_share <= ZERO or reference_price <= ZERO or desired_leverage <= 0:
        return QtyDecision(None, SkipReason.BELOW_MIN_QTY)
    wanted = follower_equity_usdt * deposit_share - max(ZERO, existing_collateral_usdt)
    if wanted <= ZERO:
        return QtyDecision(None, SkipReason.BELOW_MIN_QTY)
    max_new = max(ZERO, follower_available_usdt * margin_cap)
    if max_new <= ZERO:
        return QtyDecision(None, SkipReason.INSUFFICIENT_MARGIN)
    delta_margin = min(wanted, max_new)
    lev = effective_deposit_share_leverage(
        desired_leverage,
        venue_max_leverage=venue_max_leverage,
        operator_max_leverage=operator_max_leverage,
    )
    delta_qty = floor_to_step((delta_margin * Decimal(lev)) / reference_price, filters.step_size)
    if filters.market_max_qty > ZERO:
        rem_cap = max(ZERO, filters.market_max_qty - max(ZERO, current_qty_abs))
        if delta_qty > rem_cap:
            delta_qty = floor_to_step(rem_cap, filters.step_size)
    if delta_qty < filters.min_qty:
        return QtyDecision(
            None,
            SkipReason.INSUFFICIENT_MARGIN
            if delta_margin < wanted
            else SkipReason.BELOW_MIN_QTY,
        )
    if delta_qty * reference_price < filters.min_notional:
        return QtyDecision(
            None,
            SkipReason.INSUFFICIENT_MARGIN
            if delta_margin < wanted
            else SkipReason.BELOW_MIN_NOTIONAL,
        )
    return QtyDecision(delta_qty, None)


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
