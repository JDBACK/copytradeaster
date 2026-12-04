"""Pure leverage, liquidation, stop-selection, and margin-mode guards for target building."""

from __future__ import annotations

from decimal import Decimal
from typing import Any

from copytradeaster.domain import models as dm
from copytradeaster.master.projector import MasterState
from copytradeaster.trading.planner import quantize_price_to_tick

LIQUIDATION_MMR_CUSHION = Decimal("0.01")
ISOLATED_MARGIN_REDUCE_BUFFER_PCT = Decimal("0.02")
ISOLATED_MARGIN_REDUCE_MIN_CUSHION_USDT = Decimal("0.25")
ISOLATED_MARGIN_REDUCE_FLOOR_USDT = Decimal("1.00")


def isolated_margin_reduce_cushion(
    initial_margin: Decimal, notional: Decimal, fee_buffer: Decimal
) -> Decimal:
    """Safety cushion added to isolated margin reduction floor to prevent Aster -4051."""
    if initial_margin <= 0:
        return Decimal(0)
    pct_cushion = initial_margin * ISOLATED_MARGIN_REDUCE_BUFFER_PCT
    min_floor = min(
        ISOLATED_MARGIN_REDUCE_FLOOR_USDT,
        max(ISOLATED_MARGIN_REDUCE_MIN_CUSHION_USDT, initial_margin * Decimal("0.05")),
    )
    fee_reserve = max(Decimal(0), notional) * max(Decimal(0), fee_buffer)
    return max(min_floor, pct_cushion) + fee_reserve


def filters_for(filters_by_symbol: dict[str, dm.SymbolFilters], symbol: str) -> dm.SymbolFilters:
    if (filters := filters_by_symbol.get(symbol)) is None:
        raise KeyError(f"no filters for symbol {symbol}")
    return filters


def apply_operator_cap(leverage: int | None, operator_max_leverage: int | None) -> int | None:
    if leverage is not None and operator_max_leverage is not None:
        return min(leverage, operator_max_leverage)
    return leverage


def is_short_leg(pos: dm.PositionState) -> bool:
    """True for SHORT legs in both HEDGE (PosSide.SHORT) and ONE_WAY (qty < 0)."""
    return pos.key.pos_side == dm.PosSide.SHORT or (
        pos.key.pos_side == dm.PosSide.BOTH and pos.qty < 0
    )


def liquidation_violated(
    follower_pos: dm.PositionState, stop: Decimal, liquidation_buffer_pct: Decimal
) -> bool:
    """True when the authoritative liquidation price breaches the stop margin."""
    liq = follower_pos.liquidation_price
    if liq <= 0 or stop <= 0 or follower_pos.qty == 0:
        return False
    short = follower_pos.qty < 0 or follower_pos.key.pos_side == dm.PosSide.SHORT
    ref = follower_pos.mark_price or follower_pos.entry_price
    if ref > 0 and ((short and liq < ref) or (not short and liq > ref)):
        return False
    if short:
        return liq <= stop * (Decimal(1) + liquidation_buffer_pct)
    return liq >= stop * (Decimal(1) - liquidation_buffer_pct)


def entry_leverage_for_stop(
    expected_entry: Decimal,
    stop_price: Decimal,
    policy: dm.RiskPolicy,
    leverage: int | None,
    *,
    liquidation_buffer_pct: Decimal,
    operator_max_leverage: int | None,
    fee_buffer: Decimal,
    margin_type: str | None = None,
) -> int | None:
    """Cap entry leverage so estimated liquidation and ISOLATED collateral satisfy stop margin."""
    stop_dist = abs(expected_entry - stop_price)
    if expected_entry <= 0 or stop_dist <= 0:
        return leverage
    per_unit = stop_dist + expected_entry * (liquidation_buffer_pct + LIQUIDATION_MMR_CUSHION)
    cap = int(expected_entry // per_unit)
    if operator_max_leverage is not None:
        cap = min(cap, operator_max_leverage)
    if margin_type == "ISOLATED":
        cap = min(cap, int(expected_entry // (Decimal(2) * stop_dist * (1 + fee_buffer))))
    if leverage is None:
        return None if cap >= policy.max_leverage else max(1, cap)
    return max(1, min(leverage, cap))


def stop_usable(
    master_pos: dm.PositionState,
    stop: Decimal | None,
    *,
    venue_mark_price: Decimal | None = None,
) -> bool:
    """True when stop sits on the protective side of both leader and venue market prices."""
    if stop is None:
        return False
    ref = master_pos.mark_price if master_pos.mark_price > 0 else master_pos.entry_price
    if ref <= 0:
        return False
    if is_short_leg(master_pos):
        return stop > ref and not (
            venue_mark_price is not None and venue_mark_price > 0 and stop <= venue_mark_price
        )
    return stop < ref and not (
        venue_mark_price is not None and venue_mark_price > 0 and stop >= venue_mark_price
    )


def effective_stop(
    master_pos: dm.PositionState,
    master_stop: Decimal | None,
    follower_pos: dm.PositionState,
    *,
    venue_mark_price: Decimal | None = None,
) -> tuple[Decimal | None, str]:
    if stop_usable(master_pos, master_stop, venue_mark_price=venue_mark_price):
        return master_stop, master_pos.stop.type if master_pos.stop else "STOP_MARKET"
    if follower_pos.stop is not None:
        return follower_pos.stop.stop_price, follower_pos.stop.type
    return None, "STOP_MARKET"


def target_stop_for_existing(
    master_pos: dm.PositionState,
    master_stop: Decimal | None,
    master_stop_type: str,
    follower_pos: dm.PositionState,
    *,
    allow_naked: bool = False,
    venue_mark_price: Decimal | None = None,
) -> tuple[Decimal | None, str]:
    if stop_usable(master_pos, master_stop, venue_mark_price=venue_mark_price):
        return master_stop, master_stop_type
    if allow_naked and master_stop is None:
        return None, master_stop_type
    if follower_pos.stop is not None:
        return follower_pos.stop.stop_price, follower_pos.stop.type
    return None, master_stop_type


def quantized_master_protections(
    master_pos: dm.PositionState, filters: dm.SymbolFilters | None
) -> tuple[Decimal | None, Decimal | None]:
    raw_s = master_pos.stop.stop_price if master_pos.stop else None
    raw_tp = master_pos.take_profit.stop_price if master_pos.take_profit else None
    if filters is None or filters.tick_size <= 0:
        return raw_s, raw_tp
    short = is_short_leg(master_pos)
    q_s = quantize_price_to_tick(raw_s, filters.tick_size, round_up=short) if raw_s else None
    q_tp = quantize_price_to_tick(raw_tp, filters.tick_size, round_up=not short) if raw_tp else None
    return q_s, q_tp


def parity_margin_per_unit(
    master_pos: dm.PositionState,
    *,
    expected_price: Decimal,
    actual_leverage: int,
    desired_leverage: int,
    master_margin_type: str | None,
) -> Decimal:
    base = (
        expected_price / Decimal(actual_leverage)
        if expected_price > 0 and actual_leverage > 0
        else Decimal(0)
    )
    if master_margin_type != "ISOLATED":
        return base
    l_coll, l_abs = dm.isolated_collateral(master_pos), abs(master_pos.qty)
    l_base = (
        l_abs * master_pos.entry_price / Decimal(desired_leverage)
        if l_abs > 0 and master_pos.entry_price > 0 and desired_leverage > 0
        else None
    )
    if l_coll is None or l_coll <= 0 or l_base is None or l_base <= 0 or l_abs <= 0:
        return base
    offset = Decimal(0)
    if master_pos.entry_price > 0 and expected_price > 0:
        sign = Decimal(-1) if is_short_leg(master_pos) else Decimal(1)
        offset = max(Decimal(0), sign * (expected_price - master_pos.entry_price))
    if actual_leverage >= desired_leverage:
        parity = (l_coll / l_abs) + offset
    else:
        parity = base * max(Decimal(1), l_coll / l_base) + offset
    return max(base, parity)


def symbol_allowed(
    symbol: str,
    whitelist: set[str],
    filters_by_symbol: dict[str, Any],
    *,
    allow_dynamic_symbols: bool = False,
) -> bool:
    """True when symbol is admitted under static whitelist or dynamic exchangeInfo."""
    return (
        symbol in filters_by_symbol
        if (allow_dynamic_symbols or "*" in whitelist)
        else (symbol in whitelist)
    )


def follower_equity_usdt(actual: dm.AccountState) -> Decimal:
    """Authoritative follower equity (wallet + uPnL), falling back to available balance."""
    return actual.equity_usdt if actual.equity_usdt is not None else actual.available_usdt


def resolve_deposit_share(master: MasterState, master_pos: dm.PositionState) -> Decimal | None:
    """Resolve leader Deposit Share fraction (margin / equity) for a position."""
    if master_pos.deposit_share is not None and master_pos.deposit_share > 0:
        return master_pos.deposit_share
    coll = dm.isolated_collateral(master_pos)
    if coll is not None and coll > 0 and master.equity_usdt is not None and master.equity_usdt > 0:
        return coll / master.equity_usdt
    return None


def authoritative_master_modes(
    master: MasterState,
    whitelist: set[str],
    *,
    allow_dynamic_symbols: bool = False,
    filters_by_symbol: dict[str, Any] | None = None,
) -> dict[str, str]:
    """Return unambiguous master margin mode per admitted symbol."""
    by_sym: dict[str, set[str | None]] = {}
    flts = filters_by_symbol or {}
    for pos in master.positions.values():
        if symbol_allowed(
            pos.key.symbol, whitelist, flts, allow_dynamic_symbols=allow_dynamic_symbols
        ):
            by_sym.setdefault(pos.key.symbol, set()).add(dm.normalize_margin_type(pos.margin_type))
    return {s: next(iter(m)) for s, m in by_sym.items() if len(m) == 1 and None not in m}


def occupied_symbol_notional(actual: dm.AccountState, symbol: str, price: Decimal) -> Decimal:
    if price <= 0:
        return Decimal(0)
    return sum(
        (
            abs(p.qty) * price
            for p in actual.positions.values()
            if p.qty != 0 and p.key.symbol == symbol
        ),
        Decimal(0),
    )


def occupied_symbol_leverage(
    actual: dm.AccountState, symbol: str
) -> tuple[int | None, str | None, bool]:
    """Return (live_leverage, margin_type, has_open_leg) for an occupied symbol."""
    open_legs = [p for p in actual.positions.values() if p.qty != 0 and p.key.symbol == symbol]
    if not open_legs:
        return None, None, False
    live_lev = actual.symbol_leverages.get(symbol)
    if live_lev is None or live_lev <= 0:
        levs = [p.leverage for p in open_legs if p.leverage > 0]
        live_lev = min(levs) if levs else None
    margin = actual.symbol_margin_types.get(symbol)
    if margin is None:
        modes = {p.margin_type for p in open_legs if p.margin_type is not None}
        if len(modes) == 1:
            margin = next(iter(modes))
    return live_lev, margin, True


def isolated_margin_shortfall(
    prices: tuple[Decimal, ...], stop: Decimal | None, fee_buffer: Decimal
) -> bool:
    if stop is None:
        return True
    return min(prices) < Decimal(2) * max(abs(p - stop) for p in prices) * (1 + fee_buffer)


def flat_target(
    key: dm.PositionKey,
    leverage: int,
    *,
    hold_flat: bool = False,
    zero_reason: dm.ZeroReason | None = None,
    margin_type: str | None = None,
) -> dm.TargetPosition:
    kw = dict(
        hold_flat_until_episode_end=hold_flat, zero_reason=zero_reason, margin_type=margin_type
    )
    return dm.TargetPosition(key, Decimal(0), None, None, leverage, **kw)
