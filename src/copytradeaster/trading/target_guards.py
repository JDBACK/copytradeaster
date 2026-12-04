"""Pure leverage, liquidation, stop-selection, and margin-mode guards for target building."""

from __future__ import annotations

from decimal import Decimal

from copytradeaster.domain import models as dm
from copytradeaster.master.projector import MasterState

LIQUIDATION_MMR_CUSHION = Decimal("0.01")


def filters_for(filters_by_symbol: dict[str, dm.SymbolFilters], symbol: str) -> dm.SymbolFilters:
    if (filters := filters_by_symbol.get(symbol)) is None:
        raise KeyError(f"no filters for symbol {symbol}")
    return filters


def apply_operator_cap(leverage: int | None, operator_max_leverage: int | None) -> int | None:
    if leverage is not None and operator_max_leverage is not None:
        return min(leverage, operator_max_leverage)
    return leverage


def liquidation_violated(
    follower_pos: dm.PositionState, stop: Decimal, liquidation_buffer_pct: Decimal
) -> bool:
    """True when the authoritative liquidation price breaches the stop margin."""
    liq = follower_pos.liquidation_price
    if liq <= 0 or stop <= 0 or follower_pos.qty == 0:
        return False
    is_short = follower_pos.qty < 0 or follower_pos.key.pos_side == dm.PosSide.SHORT
    ref = follower_pos.mark_price or follower_pos.entry_price
    if ref > 0 and ((is_short and liq < ref) or (not is_short and liq > ref)):
        return False
    if is_short:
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


def stop_usable(master_pos: dm.PositionState, stop: Decimal | None) -> bool:
    """True when stop sits on the protective side of the current reference price."""
    if stop is None:
        return False
    ref = master_pos.mark_price if master_pos.mark_price > 0 else master_pos.entry_price
    return ref > 0 and (stop < ref if master_pos.qty > 0 else stop > ref)


def _select_stop(
    mpos: dm.PositionState, mstop: Decimal | None, fpos: dm.PositionState, mtype: str, fallback: str
) -> tuple[Decimal | None, str]:
    if stop_usable(mpos, mstop):
        return mstop, mtype
    return (fpos.stop.stop_price, fpos.stop.type) if fpos.stop is not None else (None, fallback)


def effective_stop(
    master_pos: dm.PositionState, master_stop: Decimal | None, follower_pos: dm.PositionState
) -> tuple[Decimal | None, str]:
    mt = master_pos.stop.type if master_pos.stop else "STOP_MARKET"
    return _select_stop(master_pos, master_stop, follower_pos, mt, "STOP_MARKET")


def target_stop_for_existing(
    master_pos: dm.PositionState,
    master_stop: Decimal | None,
    master_stop_type: str,
    follower_pos: dm.PositionState,
) -> tuple[Decimal | None, str]:
    return _select_stop(master_pos, master_stop, follower_pos, master_stop_type, master_stop_type)


def authoritative_master_modes(master: MasterState, whitelist: set[str]) -> dict[str, str]:
    """Return unambiguous master margin mode per whitelisted symbol."""
    by_sym: dict[str, set[str | None]] = {}
    for pos in master.positions.values():
        if pos.key.symbol in whitelist:
            by_sym.setdefault(pos.key.symbol, set()).add(dm.normalize_margin_type(pos.margin_type))
    return {s: next(iter(m)) for s, m in by_sym.items() if len(m) == 1 and None not in m}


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
