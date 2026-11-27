"""Pure risk engine: "% of equity at risk until stop" -> position quantity.

No I/O. All functions take/return domain types; business-boundary outcomes are
QtyDecision values, never exceptions.
"""

from __future__ import annotations

from decimal import Decimal

from copytradeaster.domain.models import (
    QtyDecision,
    RiskPolicy,
    SkipReason,
    SymbolFilters,
)

ZERO = Decimal(0)
ONE = Decimal(1)
MARGIN_SAFETY = Decimal("0.8")  # required margin may use at most 80% of available equity
DEFAULT_DEPOSIT_SHARE_MARGIN_CAP = Decimal("0.95")


def floor_to_step(value: Decimal, step: Decimal) -> Decimal:
    if step <= 0:
        return value
    return (value // step) * step


def effective_deposit_share_leverage(
    desired_leverage: int,
    *,
    venue_max_leverage: int | None = None,
    operator_max_leverage: int | None = None,
) -> int:
    """Clamp leader leverage to AsterDex venue/operator limits while keeping >= 1x."""
    leverage = max(1, int(desired_leverage))
    if venue_max_leverage is not None and venue_max_leverage > 0:
        leverage = min(leverage, int(venue_max_leverage))
    if operator_max_leverage is not None and operator_max_leverage > 0:
        leverage = min(leverage, int(operator_max_leverage))
    return max(1, leverage)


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
    """Size a position 1:1 by leader Deposit Share off follower total equity.

    Computes ``target_margin = follower_equity_usdt * deposit_share`` using total
    equity (not ``available_usdt``) so post-fill locked margin never shrinks
    subsequent trades, caps incremental margin spend to
    ``follower_available_usdt * margin_cap`` so fees never cause ``-2019``
    rejections, and clamps leverage to ``venue_max_leverage`` while preserving
    exact ``Deposit Share``.
    """
    if (
        not follower_equity_usdt.is_finite()
        or not follower_available_usdt.is_finite()
        or not deposit_share.is_finite()
        or not reference_price.is_finite()
        or not margin_cap.is_finite()
        or not existing_margin_usdt.is_finite()
    ):
        return QtyDecision(None, SkipReason.INSUFFICIENT_MARGIN)
    if follower_equity_usdt <= ZERO or margin_cap <= ZERO:
        return QtyDecision(None, SkipReason.INSUFFICIENT_MARGIN)
    if deposit_share <= ZERO or reference_price <= ZERO or desired_leverage <= 0:
        return QtyDecision(None, SkipReason.BELOW_MIN_QTY)

    existing_margin = max(ZERO, existing_margin_usdt)
    max_new_margin = max(ZERO, follower_available_usdt * margin_cap)
    target_margin = follower_equity_usdt * deposit_share
    capped_margin = min(target_margin, existing_margin + max_new_margin)
    if capped_margin <= ZERO:
        return QtyDecision(None, SkipReason.INSUFFICIENT_MARGIN)

    actual_leverage = effective_deposit_share_leverage(
        desired_leverage,
        venue_max_leverage=venue_max_leverage,
        operator_max_leverage=operator_max_leverage,
    )
    target_notional = capped_margin * Decimal(actual_leverage)
    qty_raw = target_notional / reference_price
    qty = floor_to_step(qty_raw, filters.step_size)
    if qty < filters.min_qty:
        if capped_margin < target_margin and existing_margin == ZERO:
            return QtyDecision(None, SkipReason.INSUFFICIENT_MARGIN)
        return QtyDecision(None, SkipReason.BELOW_MIN_QTY)
    if qty * reference_price < filters.min_notional:
        if capped_margin < target_margin and existing_margin == ZERO:
            return QtyDecision(None, SkipReason.INSUFFICIENT_MARGIN)
        return QtyDecision(None, SkipReason.BELOW_MIN_NOTIONAL)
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
    """Compute strictly-incremental scale-in quantity from incremental margin only.

    Guarantees ``delta_qty * reference_price / actual_leverage <= available * margin_cap``
    even when the existing position holds topped-up isolated collateral or mark price
    dropped below entry price.
    """
    if (
        not follower_equity_usdt.is_finite()
        or not follower_available_usdt.is_finite()
        or not deposit_share.is_finite()
        or not reference_price.is_finite()
        or not margin_cap.is_finite()
        or not current_qty_abs.is_finite()
        or not existing_collateral_usdt.is_finite()
    ):
        return QtyDecision(None, SkipReason.INSUFFICIENT_MARGIN)
    if follower_equity_usdt <= ZERO or margin_cap <= ZERO:
        return QtyDecision(None, SkipReason.INSUFFICIENT_MARGIN)
    if deposit_share <= ZERO or reference_price <= ZERO or desired_leverage <= 0:
        return QtyDecision(None, SkipReason.BELOW_MIN_QTY)

    target_margin = follower_equity_usdt * deposit_share
    wanted_delta_margin = target_margin - max(ZERO, existing_collateral_usdt)
    if wanted_delta_margin <= ZERO:
        return QtyDecision(None, SkipReason.BELOW_MIN_QTY)

    max_new_margin = max(ZERO, follower_available_usdt * margin_cap)
    if max_new_margin <= ZERO:
        return QtyDecision(None, SkipReason.INSUFFICIENT_MARGIN)

    delta_margin = min(wanted_delta_margin, max_new_margin)
    actual_leverage = effective_deposit_share_leverage(
        desired_leverage,
        venue_max_leverage=venue_max_leverage,
        operator_max_leverage=operator_max_leverage,
    )
    delta_notional = delta_margin * Decimal(actual_leverage)
    delta_qty = floor_to_step(delta_notional / reference_price, filters.step_size)
    if filters.market_max_qty > ZERO:
        remaining_cap = max(ZERO, filters.market_max_qty - max(ZERO, current_qty_abs))
        if delta_qty > remaining_cap:
            delta_qty = floor_to_step(remaining_cap, filters.step_size)
    if delta_qty < filters.min_qty:
        if delta_margin < wanted_delta_margin:
            return QtyDecision(None, SkipReason.INSUFFICIENT_MARGIN)
        return QtyDecision(None, SkipReason.BELOW_MIN_QTY)
    if delta_qty * reference_price < filters.min_notional:
        if delta_margin < wanted_delta_margin:
            return QtyDecision(None, SkipReason.INSUFFICIENT_MARGIN)
        return QtyDecision(None, SkipReason.BELOW_MIN_NOTIONAL)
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
    distance = abs(expected_entry - stop_price)
    if distance == 0:
        # stop==entry: division-by-zero guard; treated as "no usable stop"
        return QtyDecision(None, SkipReason.NO_STOP)
    per_unit_loss = distance * (ONE + fee_buffer_pct)
    risk_budget = equity_available * policy.risk_percent
    qty_raw = risk_budget / per_unit_loss
    qty = floor_to_step(qty_raw, filters.step_size)
    if qty < filters.min_qty:
        return QtyDecision(None, SkipReason.BELOW_MIN_QTY)
    if qty * expected_entry < filters.min_notional:
        return QtyDecision(None, SkipReason.BELOW_MIN_NOTIONAL)
    if qty > filters.market_max_qty:
        qty = floor_to_step(filters.market_max_qty, filters.step_size)
        if qty < filters.min_qty:
            return QtyDecision(None, SkipReason.BELOW_MIN_QTY)
    effective_leverage = policy.max_leverage if leverage is None else leverage
    if not margin_check(qty, expected_entry, effective_leverage, equity_available):
        return QtyDecision(None, SkipReason.INSUFFICIENT_MARGIN)
    return QtyDecision(qty, None)


def margin_check(qty: Decimal, entry: Decimal, leverage: int, equity_available: Decimal) -> bool:
    required = qty * entry / Decimal(leverage)
    return required <= equity_available * MARGIN_SAFETY


def post_fill_cap(
    policy: RiskPolicy,
    equity_available: Decimal,
    fill_price: Decimal,
    stop_price: Decimal,
    filters: SymbolFilters,
    fee_buffer_pct: Decimal,
) -> Decimal:
    """Maximum quantity allowed after an actual fill (real risk cap)."""
    distance = abs(fill_price - stop_price)
    if distance == 0:
        return ZERO
    risk_budget = equity_available * policy.risk_percent
    per_unit_loss = distance * (ONE + fee_buffer_pct)
    return floor_to_step(risk_budget / per_unit_loss, filters.step_size)


def scaled_reduce(
    actual_qty: Decimal, master_old_abs: Decimal, master_new_abs: Decimal, filters: SymbolFilters
) -> Decimal:
    """Proportional reduction of follower quantity by master's relative change."""
    if master_old_abs == 0:
        return ZERO
    return floor_to_step(actual_qty * master_new_abs / master_old_abs, filters.step_size)


def deviation_exceeded(expected_entry: Decimal, actual_fill: Decimal, policy: RiskPolicy) -> bool:
    """Strictly-greater-than threshold comparison."""
    return abs(actual_fill - expected_entry) / expected_entry > policy.max_entry_deviation_pct
