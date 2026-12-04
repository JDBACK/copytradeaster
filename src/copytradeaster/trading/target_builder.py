"""Per-follower desired target-state calculation pipeline.

Decomposes target sizing, leverage/liquidation guards, ISOLATED collateral
gates, margin-mode mirroring, proportional reductions, and account-level risk
budgeting into small, testable stages.
"""

from __future__ import annotations

from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from decimal import Decimal
from typing import Any

from copytradeaster.aster.trading_api import AsterClient
from copytradeaster.domain.models import (
    AccountState,
    PositionKey,
    PositionState,
    PosSide,
    QtyDecision,
    RiskPolicy,
    SkipReason,
    SymbolFilters,
    TargetPosition,
    ZeroReason,
    isolated_collateral,
    normalize_margin_type,
)
from copytradeaster.logging_utils import get_logger
from copytradeaster.master.projector import MasterState
from copytradeaster.risk.engine import (
    DEFAULT_DEPOSIT_SHARE_MARGIN_CAP,
    deposit_share_quantity,
    deposit_share_scale_in_delta,
    deviation_exceeded,
    effective_deposit_share_leverage,
    entry_quantity,
    floor_to_step,
    post_fill_cap,
    scaled_reduce,
)
from copytradeaster.storage.repositories import SyncBasisRepo
from copytradeaster.trading.leverage import LeverageManager
from copytradeaster.trading.planner import (
    effective_margin_sync_min_delta,
    quantize_price_to_tick,
)

log = get_logger(__name__)

LIQUIDATION_MMR_CUSHION = Decimal("0.01")
ISOLATED_MARGIN_REDUCE_BUFFER_PCT = Decimal("0.02")
ISOLATED_MARGIN_REDUCE_MIN_CUSHION_USDT = Decimal("0.25")
ISOLATED_MARGIN_REDUCE_FLOOR_USDT = Decimal("1.00")


def isolated_margin_reduce_cushion(
    initial_margin: Decimal,
    notional: Decimal,
    fee_buffer: Decimal,
) -> Decimal:
    """Safety cushion added to the isolated margin reduction floor (EX-1).

    Prevents AsterDex ``-4051`` (Isolated balance insufficient) when live mark
    price drifts adversely or exchange fee/MMR reserves eat into free margin
    between snapshot read and ``POST /fapi/v3/positionMargin(type=2)``.
    Uses ``max(1.00, 2% * initial_margin)`` scaled down cleanly for tiny
    micro-positions (``< 50 USDT`` margin) plus ``notional * fee_buffer``.
    """
    if initial_margin <= 0:
        return Decimal(0)
    pct_cushion = initial_margin * ISOLATED_MARGIN_REDUCE_BUFFER_PCT
    min_floor = min(
        ISOLATED_MARGIN_REDUCE_FLOOR_USDT,
        max(ISOLATED_MARGIN_REDUCE_MIN_CUSHION_USDT, initial_margin * Decimal("0.05")),
    )
    fee_reserve = max(Decimal(0), notional) * max(Decimal(0), fee_buffer)
    return max(min_floor, pct_cushion) + fee_reserve


@dataclass(slots=True)
class SkipRecord:
    symbol: str
    reason: SkipReason
    pos_side: PosSide = PosSide.BOTH
    trade_id: int | None = None


def filters_for(filters_by_symbol: dict[str, SymbolFilters], symbol: str) -> SymbolFilters:
    filters = filters_by_symbol.get(symbol)
    if filters is None:
        raise KeyError(f"no filters for symbol {symbol}")
    return filters


def apply_operator_cap(leverage: int | None, operator_max_leverage: int | None) -> int | None:
    """Clamp a resolved leverage to the operator safety ceiling (PM-B7)."""
    if leverage is None:
        return None
    if operator_max_leverage is not None and leverage > operator_max_leverage:
        return operator_max_leverage
    return leverage


def liquidation_violated(
    follower_pos: PositionState, stop: Decimal, liquidation_buffer_pct: Decimal
) -> bool:
    """True when the authoritative liquidation price breaches the stop margin (PM-B7)."""
    liq = follower_pos.liquidation_price
    if liq <= 0 or stop <= 0 or follower_pos.qty == 0:
        return False
    is_short = follower_pos.qty < 0 or follower_pos.key.pos_side == PosSide.SHORT
    reference = follower_pos.mark_price or follower_pos.entry_price
    if reference > 0:
        if is_short and liq < reference:
            return False
        if not is_short and liq > reference:
            return False
    if is_short:
        return liq <= stop * (Decimal(1) + liquidation_buffer_pct)
    return liq >= stop * (Decimal(1) - liquidation_buffer_pct)


def entry_leverage_for_stop(
    expected_entry: Decimal,
    stop_price: Decimal,
    policy: RiskPolicy,
    leverage: int | None,
    *,
    liquidation_buffer_pct: Decimal,
    operator_max_leverage: int | None,
    fee_buffer: Decimal,
    margin_type: str | None = None,
) -> int | None:
    """Cap entry leverage so estimated liquidation & ISOLATED collateral satisfy stop margin."""
    stop_distance = abs(expected_entry - stop_price)
    if expected_entry <= 0 or stop_distance <= 0:
        return leverage
    per_unit = stop_distance + expected_entry * (liquidation_buffer_pct + LIQUIDATION_MMR_CUSHION)
    invariant_cap = int(expected_entry // per_unit)
    cap = (
        invariant_cap
        if operator_max_leverage is None
        else min(invariant_cap, operator_max_leverage)
    )
    if margin_type == "ISOLATED":
        collateral_cap = int(expected_entry // (Decimal(2) * stop_distance * (1 + fee_buffer)))
        cap = min(cap, collateral_cap)
    if leverage is None:
        if cap >= policy.max_leverage:
            return None
        return max(1, cap)
    return max(1, min(leverage, cap))


def is_short_leg(pos: PositionState) -> bool:
    """True for SHORT legs in both HEDGE (explicit PosSide.SHORT) and ONE_WAY (qty < 0)."""
    return pos.key.pos_side == PosSide.SHORT or (pos.key.pos_side == PosSide.BOTH and pos.qty < 0)


def stop_usable(
    master_pos: PositionState,
    stop: Decimal | None,
    *,
    venue_mark_price: Decimal | None = None,
) -> bool:
    """Usable = sits on the protective side of BOTH leader and venue market prices."""
    if stop is None:
        return False
    reference = master_pos.mark_price if master_pos.mark_price > 0 else master_pos.entry_price
    if reference <= 0:
        return False
    if is_short_leg(master_pos):
        return stop > reference and not (
            venue_mark_price is not None and venue_mark_price > 0 and stop <= venue_mark_price
        )
    return stop < reference and not (
        venue_mark_price is not None and venue_mark_price > 0 and stop >= venue_mark_price
    )


def effective_stop(
    master_pos: PositionState,
    master_stop: Decimal | None,
    follower_pos: PositionState,
    *,
    venue_mark_price: Decimal | None = None,
) -> tuple[Decimal | None, str]:
    """Stop level to size against: master's when usable, else the follower's own stop."""
    if stop_usable(master_pos, master_stop, venue_mark_price=venue_mark_price):
        return master_stop, master_pos.stop.type if master_pos.stop else "STOP_MARKET"
    if follower_pos.stop is not None:
        return follower_pos.stop.stop_price, follower_pos.stop.type
    return None, "STOP_MARKET"


def target_stop_for_existing(
    master_pos: PositionState,
    master_stop: Decimal | None,
    master_stop_type: str,
    follower_pos: PositionState,
    *,
    allow_naked: bool = False,
    venue_mark_price: Decimal | None = None,
) -> tuple[Decimal | None, str]:
    """Protection policy for an existing follower position (safety-first)."""
    if stop_usable(master_pos, master_stop, venue_mark_price=venue_mark_price):
        return master_stop, master_stop_type
    if allow_naked and master_stop is None:
        return None, master_stop_type
    if follower_pos.stop is not None:
        return follower_pos.stop.stop_price, follower_pos.stop.type
    return None, master_stop_type


def _venue_mark_price(
    ctx: TargetBuildContext, key: PositionKey, follower_pos: PositionState | None
) -> Decimal | None:
    if follower_pos is not None and follower_pos.mark_price > 0:
        return follower_pos.mark_price
    mark = ctx.actual.symbol_mark_prices.get(key.symbol)
    if mark is not None and mark > 0:
        return mark
    return None


def _quantized_master_protections(
    master_pos: PositionState, filters: SymbolFilters | None
) -> tuple[Decimal | None, Decimal | None]:
    raw_stop = master_pos.stop.stop_price if master_pos.stop else None
    raw_tp = master_pos.take_profit.stop_price if master_pos.take_profit else None
    if filters is None or filters.tick_size <= 0:
        return raw_stop, raw_tp
    short = is_short_leg(master_pos)
    q_stop = (
        quantize_price_to_tick(raw_stop, filters.tick_size, round_up=short)
        if raw_stop is not None
        else None
    )
    q_tp = (
        quantize_price_to_tick(raw_tp, filters.tick_size, round_up=not short)
        if raw_tp is not None
        else None
    )
    return q_stop, q_tp


def _parity_margin_per_unit(
    master_pos: PositionState,
    *,
    expected_price: Decimal,
    actual_leverage: int,
    desired_leverage: int,
    master_margin_type: str | None,
) -> Decimal:
    base_per_unit = (
        expected_price / Decimal(actual_leverage)
        if expected_price > 0 and actual_leverage > 0
        else Decimal(0)
    )
    if master_margin_type != "ISOLATED":
        return base_per_unit
    leader_collateral = isolated_collateral(master_pos)
    leader_abs = abs(master_pos.qty)
    leader_base = (
        leader_abs * master_pos.entry_price / Decimal(desired_leverage)
        if leader_abs > 0 and master_pos.entry_price > 0 and desired_leverage > 0
        else None
    )
    if (
        leader_collateral is None
        or leader_collateral <= 0
        or leader_base is None
        or leader_base <= 0
        or leader_abs <= 0
    ):
        return base_per_unit
    entry_offset_per_unit = Decimal(0)
    if master_pos.entry_price > 0 and expected_price > 0:
        side_sign = Decimal(-1) if is_short_leg(master_pos) else Decimal(1)
        entry_offset_per_unit = max(
            Decimal(0), side_sign * (expected_price - master_pos.entry_price)
        )
    if actual_leverage >= desired_leverage:
        parity = (leader_collateral / leader_abs) + entry_offset_per_unit
    else:
        leader_factor = max(Decimal(1), leader_collateral / leader_base)
        parity = base_per_unit * leader_factor + entry_offset_per_unit
    return max(base_per_unit, parity)


def symbol_allowed(
    symbol: str,
    whitelist: set[str],
    filters_by_symbol: dict[str, Any],
    *,
    allow_dynamic_symbols: bool = False,
) -> bool:
    """True when ``symbol`` is admitted under static whitelist or dynamic exchangeInfo."""
    if allow_dynamic_symbols or "*" in whitelist:
        return symbol in filters_by_symbol
    return symbol in whitelist


def follower_equity_usdt(actual: AccountState) -> Decimal:
    """Authoritative follower equity (wallet + uPnL), falling back to available balance."""
    return actual.equity_usdt if actual.equity_usdt is not None else actual.available_usdt


def resolve_deposit_share(master: MasterState, master_pos: PositionState) -> Decimal | None:
    """Resolve leader Deposit Share fraction (margin / equity) for a position."""
    if master_pos.deposit_share is not None and master_pos.deposit_share > 0:
        return master_pos.deposit_share
    collateral = isolated_collateral(master_pos)
    if (
        collateral is not None
        and collateral > 0
        and master.equity_usdt is not None
        and master.equity_usdt > 0
    ):
        return collateral / master.equity_usdt
    return None


def authoritative_master_modes(
    master: MasterState,
    whitelist: set[str],
    *,
    allow_dynamic_symbols: bool = False,
    filters_by_symbol: dict[str, Any] | None = None,
) -> dict[str, str]:
    """Return unambiguous master margin mode per admitted symbol."""
    master_modes_by_symbol: dict[str, set[str | None]] = {}
    filters = filters_by_symbol or {}
    for position in master.positions.values():
        if not symbol_allowed(
            position.key.symbol,
            whitelist,
            filters,
            allow_dynamic_symbols=allow_dynamic_symbols,
        ):
            continue
        master_modes_by_symbol.setdefault(position.key.symbol, set()).add(
            normalize_margin_type(position.margin_type)
        )
    return {
        symbol: next(iter(modes))
        for symbol, modes in master_modes_by_symbol.items()
        if len(modes) == 1 and None not in modes
    }


@dataclass(slots=True)
class TargetBuildContext:
    account_id: str
    master: MasterState
    actual: AccountState
    policy: RiskPolicy
    client: AsterClient | None
    master_fresh: bool
    entries_allowed: bool
    whitelist: set[str]
    filters_by_symbol: dict[str, Any]
    fee_buffer: Decimal
    leverage: LeverageManager | None
    operator_max_leverage: int | None
    liquidation_buffer_pct: Decimal
    max_total_risk_pct: Decimal | None
    basis: SyncBasisRepo | None
    skip_record: Callable[[PositionKey, SkipReason], Awaitable[SkipRecord]]
    external_close_block_reason: Callable[[str, PositionKey], Awaitable[str | None]]
    own_protective_filled: Callable[[str, PositionKey], Awaitable[bool]]
    ended_by_own_protective: Callable[[str, PositionKey], Awaitable[bool]]
    prev_master_abs: Callable[[str, PositionKey], Awaitable[Decimal | None]]
    sizing_mode: str = "stop_risk"
    allow_naked_positions: bool = False
    allow_dynamic_symbols: bool = False
    deposit_share_margin_cap: Decimal = DEFAULT_DEPOSIT_SHARE_MARGIN_CAP
    margin_sync_min_delta_usdt: Decimal = Decimal("1.0")
    remaining_margin_budget: Decimal | None = None
    unsafe_entry_skip_reason: (
        Callable[[str, PositionKey, Decimal | None], Awaitable[SkipReason | None]] | None
    ) = None
    symbol_master_min_leverage: dict[str, int] | None = None
    margin_sync_only: bool = False


def _occupied_symbol_notional(actual: AccountState, symbol: str, price: Decimal) -> Decimal:
    """Sum of open leg notionals on ``symbol`` valued at ``price``."""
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


async def _cap_qty_to_isolated_bracket(
    ctx: TargetBuildContext,
    symbol: str,
    master_pos: PositionState,
    *,
    occupied_lev: int,
    existing_notional: Decimal,
    wanted_qty: Decimal,
    price: Decimal,
    filters: SymbolFilters,
) -> Decimal:
    """Cap added qty so total symbol notional stays within the occupied ISOLATED bracket."""
    if wanted_qty <= 0 or price <= 0 or filters.step_size <= 0:
        return Decimal(0)
    max_notional_fn = getattr(ctx.leverage, "max_notional_for_leverage", None)
    if callable(max_notional_fn):
        cap_notional = max_notional_fn(symbol, occupied_lev)
        if cap_notional is not None:
            remaining = max(Decimal(0), cap_notional - existing_notional)
            max_qty = floor_to_step(remaining / price, filters.step_size)
            return min(wanted_qty, max_qty)
    step = filters.step_size
    wanted_steps = int(wanted_qty // step)
    if wanted_steps <= 0:
        return Decimal(0)
    lo = 0
    hi = wanted_steps
    while lo < hi:
        mid = (lo + hi + 1) // 2
        cand_notional = existing_notional + (Decimal(mid) * step * price)
        _, cand_vmax = await _resolve_deposit_share_leverage(
            ctx, symbol, master_pos, notional=cand_notional
        )
        if cand_vmax is None or cand_vmax >= occupied_lev:
            lo = mid
        else:
            hi = mid - 1
    return Decimal(lo) * step


def _occupied_symbol_leverage(
    actual: AccountState, symbol: str
) -> tuple[int | None, str | None, bool]:
    """Return ``(live_leverage, margin_type, has_open_leg)`` for an occupied symbol."""
    open_legs = [p for p in actual.positions.values() if p.qty != 0 and p.key.symbol == symbol]
    if not open_legs:
        return None, None, False
    live_lev = actual.symbol_leverages.get(symbol)
    if live_lev is None or live_lev <= 0:
        levs = [p.leverage for p in open_legs if p.leverage > 0]
        live_lev = min(levs) if levs else None
    margin_type = actual.symbol_margin_types.get(symbol)
    if margin_type is None:
        modes = {p.margin_type for p in open_legs if p.margin_type is not None}
        if len(modes) == 1:
            margin_type = next(iter(modes))
    return live_lev, margin_type, True


def _effective_deposit_share_symbol_leverage(
    ctx: TargetBuildContext,
    key: PositionKey,
    resolved_lev: int,
    *,
    master_margin_type: str | None,
) -> int:
    """Align Deposit Share leverage with live exchange per-symbol constraints.

    Exchange leverage is shared across both HEDGE legs of a symbol, and AsterDex
    rejects leverage downshifts on occupied ISOLATED symbols (error ``-4161``).
    Sizing ``qty`` against the effective live leverage here prevents ``planner.py``
    from clamping leverage after sizing and avoids illegal ``SET_LEVERAGE``
    downshift prerequisites.
    """
    occupied_lev, occupied_mode, has_open = _occupied_symbol_leverage(ctx.actual, key.symbol)
    if has_open and occupied_lev is not None and occupied_lev > 0:
        has_opposite_open = any(
            p.qty != 0 and p.key.symbol == key.symbol and p.key != key
            for p in ctx.actual.positions.values()
        )
        is_isolated_occupied = occupied_mode == "ISOLATED" or (
            occupied_mode is None and master_margin_type == "ISOLATED"
        )
        effective = resolved_lev
        if has_opposite_open:
            effective = min(effective, occupied_lev)
        if is_isolated_occupied:
            effective = max(effective, occupied_lev)
        return effective
    if ctx.symbol_master_min_leverage is not None:
        shared_min = ctx.symbol_master_min_leverage.get(key.symbol)
        if shared_min is not None and shared_min > 0:
            return min(resolved_lev, shared_min)
    return resolved_lev


async def _resolve_deposit_share_leverage(
    ctx: TargetBuildContext,
    symbol: str,
    master_pos: PositionState,
    *,
    notional: Decimal | None = None,
) -> tuple[int | None, int | None]:
    """Resolve actual leverage (clamped to notional-tier venue/operator max) for Deposit Share."""
    desired = master_pos.leverage if master_pos.leverage > 0 else ctx.policy.max_leverage
    venue_max: int | None = None
    if ctx.leverage is not None:
        ensure = getattr(ctx.leverage, "ensure_symbol_max_leverage", None)
        if callable(ensure):
            if notional is not None and isinstance(ctx.leverage, LeverageManager):
                venue_max = await ensure(symbol, notional=notional)
            else:
                try:
                    venue_max = (
                        await ensure(symbol, notional=notional)
                        if notional is not None
                        else await ensure(symbol)
                    )
                except TypeError:
                    venue_max = await ensure(symbol)
        elif hasattr(ctx.leverage, "venue_max"):
            try:
                venue_max = (
                    ctx.leverage.venue_max(symbol, notional=notional)
                    if notional is not None
                    else ctx.leverage.venue_max(symbol)
                )
            except TypeError:
                venue_max = ctx.leverage.venue_max(symbol)
        if venue_max is None and ctx.leverage.is_ready(ctx.account_id, symbol):
            venue_max = ctx.leverage.confirmed(ctx.account_id, symbol)
        if venue_max is None:
            ctx.leverage.request_prepare(ctx.account_id, symbol)
            return None, None
    elif ctx.client is not None:
        resolver = getattr(ctx.client, "max_leverage", None)
        if callable(resolver):
            value = await resolver(ctx.account_id, symbol)
            if isinstance(value, bool) or not isinstance(value, int) or value <= 0:
                raise ValueError("invalid exchange maximum leverage")
            venue_max = value
    actual_leverage = effective_deposit_share_leverage(
        desired,
        venue_max_leverage=venue_max,
        operator_max_leverage=ctx.operator_max_leverage,
    )
    return actual_leverage, venue_max


async def _resolve_legacy_leverage(
    ctx: TargetBuildContext, symbol: str, master_pos: PositionState
) -> int:
    if ctx.client is not None:
        resolver = getattr(ctx.client, "max_leverage", None)
        if callable(resolver):
            value = await resolver(ctx.account_id, symbol)
            if isinstance(value, bool) or not isinstance(value, int) or value <= 0:
                raise ValueError("invalid exchange maximum leverage")
            capped = apply_operator_cap(value, ctx.operator_max_leverage)
            assert capped is not None
            return capped
        if isinstance(ctx.client, AsterClient):
            raise RuntimeError("AsterClient maximum leverage operation is unavailable")
    resolved = (
        min(master_pos.leverage, ctx.policy.max_leverage)
        if master_pos.leverage > 0
        else ctx.policy.max_leverage
    )
    capped = apply_operator_cap(resolved, ctx.operator_max_leverage)
    assert capped is not None
    return capped


def _build_master_closed_targets(ctx: TargetBuildContext) -> list[TargetPosition]:
    targets: list[TargetPosition] = []
    for key, pos in ctx.actual.positions.items():
        if not symbol_allowed(
            key.symbol,
            ctx.whitelist,
            ctx.filters_by_symbol,
            allow_dynamic_symbols=ctx.allow_dynamic_symbols,
        ):
            continue
        mpos = ctx.master.positions.get(key)
        if mpos is None or mpos.qty == 0:
            if ctx.master.is_scrolled:
                visible = ctx.master.visible_keys
                open_episodes = ctx.master.open_episode_keys
                episode_still_open = open_episodes is None or key in open_episodes
                if episode_still_open and (visible is None or key not in visible):
                    continue
            targets.append(
                TargetPosition(
                    key=key,
                    qty=Decimal(0),
                    stop_price=None,
                    tp_price=None,
                    leverage=pos.leverage,
                    zero_reason=ZeroReason.MASTER_CLOSED,
                )
            )
    return targets


async def _check_episode_latches(
    ctx: TargetBuildContext,
    key: PositionKey,
    follower_pos: PositionState | None,
) -> tuple[TargetPosition, SkipRecord] | None:
    leverage = (
        follower_pos.leverage
        if follower_pos is not None
        else ctx.actual.symbol_leverages.get(key.symbol, 0)
    )
    close_block_reason = await ctx.external_close_block_reason(ctx.account_id, key)
    if close_block_reason is not None:
        target = TargetPosition(
            key=key,
            qty=Decimal(0),
            stop_price=None,
            tp_price=None,
            leverage=leverage,
            hold_flat_until_episode_end=True,
            zero_reason=ZeroReason.EXTERNAL_FOLLOWER_CLOSE,
        )
        reason = (
            SkipReason.UPGRADE_FLAT_CAUSE_UNKNOWN
            if close_block_reason == "UPGRADE_FLAT_CAUSE_UNKNOWN"
            else SkipReason.EXTERNAL_FOLLOWER_CLOSE
        )
        return target, await ctx.skip_record(key, reason)

    if ctx.basis is not None and await ctx.own_protective_filled(ctx.account_id, key):
        target = TargetPosition(
            key=key,
            qty=Decimal(0),
            stop_price=None,
            tp_price=None,
            leverage=leverage,
            hold_flat_until_episode_end=True,
            zero_reason=ZeroReason.OWN_PROTECTIVE_FILLED,
        )
        return target, await ctx.skip_record(key, SkipReason.OWN_PROTECTIVE_FILLED)
    return None


async def _compute_fresh_entry_target(
    ctx: TargetBuildContext,
    key: PositionKey,
    master_pos: PositionState,
    follower_pos: PositionState | None,
    master_margin_type: str | None,
    follower_margin_type: str | None,
) -> tuple[TargetPosition | None, SkipRecord | None]:
    if master_margin_type is None:
        return None, await ctx.skip_record(key, SkipReason.MARGIN_TYPE_UNKNOWN)
    if follower_margin_type != master_margin_type and any(
        pos.qty != 0 and pos.key.symbol == key.symbol for pos in ctx.actual.positions.values()
    ):
        orphan_target = None
        if follower_pos is not None and any(
            protection is not None
            for protection in (
                follower_pos.stop,
                follower_pos.take_profit,
                *follower_pos.extra_stops,
                *follower_pos.extra_tps,
            )
        ):
            orphan_target = TargetPosition(
                key=key,
                qty=Decimal(0),
                stop_price=None,
                tp_price=None,
                leverage=follower_pos.leverage,
                margin_type=master_margin_type,
            )
        return orphan_target, await ctx.skip_record(key, SkipReason.MARGIN_TYPE_MISMATCH)

    filters = filters_for(ctx.filters_by_symbol, key.symbol)
    master_stop, master_tp = _quantized_master_protections(master_pos, filters)
    master_stop_type = master_pos.stop.type if master_pos.stop else "STOP_MARKET"
    master_tp_type = master_pos.take_profit.type if master_pos.take_profit else "TAKE_PROFIT_MARKET"

    venue_mark = _venue_mark_price(ctx, key, follower_pos)
    if venue_mark is None and master_stop is not None and ctx.client is not None:
        mark_prices_fn = getattr(ctx.client, "mark_prices", None)
        if callable(mark_prices_fn):
            try:
                fetched_marks = await mark_prices_fn((key.symbol,))
                if isinstance(fetched_marks, dict):
                    candidate_mark = fetched_marks.get(key.symbol)
                    if isinstance(candidate_mark, Decimal) and candidate_mark > 0:
                        venue_mark = candidate_mark
            except Exception:  # noqa: BLE001 - best-effort quote check
                pass

    has_usable_stop = stop_usable(master_pos, master_stop, venue_mark_price=venue_mark)
    if ctx.unsafe_entry_skip_reason is not None:
        latched_reason = await ctx.unsafe_entry_skip_reason(ctx.account_id, key, master_stop)
        if latched_reason is not None:
            return None, await ctx.skip_record(key, latched_reason)

    if ctx.sizing_mode == "deposit_share":
        if not has_usable_stop and not ctx.allow_naked_positions:
            return None, await ctx.skip_record(key, SkipReason.NO_STOP)
        target_stop = master_stop if has_usable_stop else None
        expected = master_pos.mark_price if master_pos.mark_price > 0 else master_pos.entry_price
        if (
            master_pos.entry_price > 0
            and expected > 0
            and deviation_exceeded(master_pos.entry_price, expected, ctx.policy)
        ):
            return None, await ctx.skip_record(key, SkipReason.ENTRY_DEVIATION)
        if not ctx.master_fresh or not ctx.master.stream_is_live:
            return None, await ctx.skip_record(key, SkipReason.STALE_MASTER)
        if await ctx.ended_by_own_protective(ctx.account_id, key):
            return None, await ctx.skip_record(key, SkipReason.OWN_PROTECTIVE_FILLED)
        if ctx.basis is not None and await ctx.basis.is_zero_target(
            ctx.account_id, key.symbol, key.pos_side.value
        ):
            return None, await ctx.skip_record(key, SkipReason.INTENTIONAL_FLAT)
        if not ctx.entries_allowed:
            return None, await ctx.skip_record(key, SkipReason.PAUSED)

        share = resolve_deposit_share(ctx.master, master_pos)
        leader_collateral = isolated_collateral(master_pos)
        if (
            share is None
            or share > Decimal("1")
            or (
                leader_collateral is not None
                and ctx.master.equity_usdt is not None
                and ctx.master.equity_usdt > 0
                and leader_collateral > ctx.master.equity_usdt
            )
        ):
            return None, await ctx.skip_record(key, SkipReason.INSUFFICIENT_MARGIN)

        actual_leverage, venue_max = await _resolve_deposit_share_leverage(
            ctx, key.symbol, master_pos
        )
        if actual_leverage is None:
            return None, await ctx.skip_record(key, SkipReason.LEVERAGE_NOT_READY)
        actual_leverage = _effective_deposit_share_symbol_leverage(
            ctx, key, actual_leverage, master_margin_type=master_margin_type
        )

        budget = (
            ctx.remaining_margin_budget
            if ctx.remaining_margin_budget is not None
            else max(Decimal(0), ctx.actual.available_usdt * ctx.deposit_share_margin_cap)
        )
        desired_leverage = (
            master_pos.leverage if master_pos.leverage > 0 else ctx.policy.max_leverage
        )
        leader_base = (
            abs(master_pos.qty) * master_pos.entry_price / Decimal(desired_leverage)
            if abs(master_pos.qty) > 0 and master_pos.entry_price > 0 and desired_leverage > 0
            else None
        )

        def _size_entry(lev: int, vmax: int | None) -> tuple[QtyDecision, Decimal]:
            req_margin_per_unit = _parity_margin_per_unit(
                master_pos,
                expected_price=expected,
                actual_leverage=lev,
                desired_leverage=desired_leverage,
                master_margin_type=master_margin_type,
            )
            if (
                leader_collateral is not None
                and leader_collateral > 0
                and leader_base is not None
                and leader_base > 0
                and ctx.master.equity_usdt is not None
                and ctx.master.equity_usdt > 0
            ):
                # Exact 1:1 exposure scaling from leader qty * (follower_equity / master_equity)
                # * (min(actual_leverage, desired_leverage) / desired_leverage), budgeting full
                # liquidation-parity collateral per unit so tight balances or Hedge Mode legs
                # never starve parity or amplify exposure above 1:1 when ISOLATED holds higher lev.
                follower_eq = follower_equity_usdt(ctx.actual)
                if follower_eq <= 0 or budget <= 0:
                    return QtyDecision(None, SkipReason.INSUFFICIENT_MARGIN), req_margin_per_unit
                if expected <= 0:
                    return QtyDecision(None, SkipReason.BELOW_MIN_QTY), req_margin_per_unit
                sizing_lev = min(lev, desired_leverage)
                raw_qty = (abs(master_pos.qty) * follower_eq * Decimal(sizing_lev)) / (
                    ctx.master.equity_usdt * Decimal(desired_leverage)
                )
                target_qty = floor_to_step(raw_qty, filters.step_size)
                max_affordable = (
                    floor_to_step(
                        max(Decimal(0), budget) / req_margin_per_unit,
                        filters.step_size,
                    )
                    if req_margin_per_unit > 0
                    else Decimal(0)
                )
                qty_final = min(target_qty, max_affordable)
                if filters.market_max_qty > 0 and qty_final > filters.market_max_qty:
                    qty_final = floor_to_step(filters.market_max_qty, filters.step_size)
                if qty_final < filters.min_qty:
                    return (
                        QtyDecision(
                            None,
                            SkipReason.INSUFFICIENT_MARGIN
                            if target_qty >= filters.min_qty and max_affordable < target_qty
                            else SkipReason.BELOW_MIN_QTY,
                        ),
                        req_margin_per_unit,
                    )
                if qty_final * expected < filters.min_notional:
                    return (
                        QtyDecision(
                            None,
                            SkipReason.INSUFFICIENT_MARGIN
                            if max_affordable < target_qty
                            else SkipReason.BELOW_MIN_NOTIONAL,
                        ),
                        req_margin_per_unit,
                    )
                return QtyDecision(qty_final, None), req_margin_per_unit
            effective_vmax = min(vmax, lev) if vmax is not None else lev
            return (
                deposit_share_quantity(
                    follower_equity_usdt(ctx.actual),
                    budget,
                    share,
                    expected,
                    desired_leverage,
                    filters,
                    venue_max_leverage=effective_vmax,
                    operator_max_leverage=ctx.operator_max_leverage,
                    margin_cap=Decimal(1),
                    existing_margin_usdt=Decimal(0),
                ),
                req_margin_per_unit,
            )

        occupied_lev, occupied_mode, has_open = _occupied_symbol_leverage(ctx.actual, key.symbol)
        is_isolated_occupied = (
            has_open
            and occupied_lev is not None
            and occupied_lev > 0
            and (
                occupied_mode == "ISOLATED"
                or (occupied_mode is None and master_margin_type == "ISOLATED")
            )
        )
        decision, required_margin_per_unit = _size_entry(actual_leverage, venue_max)
        if decision.qty is not None and expected > 0:
            existing_notional = _occupied_symbol_notional(ctx.actual, key.symbol, expected)
            est_notional = existing_notional + decision.qty * expected
            notional_lev, notional_vmax = await _resolve_deposit_share_leverage(
                ctx, key.symbol, master_pos, notional=est_notional
            )
            if notional_lev is not None:
                eff_notional_lev = _effective_deposit_share_symbol_leverage(
                    ctx, key, notional_lev, master_margin_type=master_margin_type
                )
                if eff_notional_lev < actual_leverage:
                    actual_leverage = eff_notional_lev
                    venue_max = (
                        eff_notional_lev
                        if is_isolated_occupied
                        and notional_vmax is not None
                        and notional_vmax < eff_notional_lev
                        else notional_vmax
                    )
                    decision, required_margin_per_unit = _size_entry(actual_leverage, venue_max)
                    if decision.qty is not None:
                        est_notional = existing_notional + decision.qty * expected
                        _, notional_vmax = await _resolve_deposit_share_leverage(
                            ctx, key.symbol, master_pos, notional=est_notional
                        )
            if (
                decision.qty is not None
                and is_isolated_occupied
                and notional_vmax is not None
                and notional_vmax < actual_leverage
            ):
                capped_qty = await _cap_qty_to_isolated_bracket(
                    ctx,
                    key.symbol,
                    master_pos,
                    occupied_lev=actual_leverage,
                    existing_notional=existing_notional,
                    wanted_qty=decision.qty,
                    price=expected,
                    filters=filters,
                )
                if capped_qty < filters.min_qty or capped_qty * expected < filters.min_notional:
                    decision = QtyDecision(None, SkipReason.INSUFFICIENT_MARGIN)
                else:
                    decision = QtyDecision(capped_qty, None)

        if decision.reason is not None:
            log.debug(
                "deposit_share entry skip %s %s: eq=%s avail=%s share=%s entry=%s reason=%s",
                ctx.account_id,
                key.symbol,
                follower_equity_usdt(ctx.actual),
                ctx.actual.available_usdt,
                share,
                expected,
                decision.reason,
            )
            return None, await ctx.skip_record(key, decision.reason)

        assert decision.qty is not None
        spent = decision.qty * required_margin_per_unit
        if ctx.remaining_margin_budget is not None:
            ctx.remaining_margin_budget = max(Decimal(0), ctx.remaining_margin_budget - spent)
        qty = -decision.qty if is_short_leg(master_pos) else decision.qty
        return (
            TargetPosition(
                key=key,
                qty=qty,
                stop_price=target_stop,
                tp_price=master_tp,
                stop_type=master_stop_type,
                tp_type=master_tp_type,
                leverage=actual_leverage,
                margin_type=master_margin_type,
                allow_naked=ctx.allow_naked_positions,
            ),
            None,
        )

    if not has_usable_stop:
        return None, await ctx.skip_record(key, SkipReason.NO_STOP)
    assert master_stop is not None

    expected = master_pos.mark_price if master_pos.mark_price > 0 else master_pos.entry_price
    if (
        master_pos.entry_price > 0
        and expected > 0
        and deviation_exceeded(master_pos.entry_price, expected, ctx.policy)
    ):
        return None, await ctx.skip_record(key, SkipReason.ENTRY_DEVIATION)
    if not ctx.master_fresh or not ctx.master.stream_is_live:
        return None, await ctx.skip_record(key, SkipReason.STALE_MASTER)
    if await ctx.ended_by_own_protective(ctx.account_id, key):
        return None, await ctx.skip_record(key, SkipReason.OWN_PROTECTIVE_FILLED)
    if ctx.basis is not None and await ctx.basis.is_zero_target(
        ctx.account_id, key.symbol, key.pos_side.value
    ):
        return None, await ctx.skip_record(key, SkipReason.INTENTIONAL_FLAT)
    if not ctx.entries_allowed:
        return None, await ctx.skip_record(key, SkipReason.PAUSED)

    if ctx.leverage is not None:
        if not ctx.leverage.is_ready(ctx.account_id, key.symbol):
            ctx.leverage.request_prepare(ctx.account_id, key.symbol)
            return None, await ctx.skip_record(key, SkipReason.LEVERAGE_NOT_READY)
        leverage: int | None = apply_operator_cap(
            ctx.leverage.confirmed(ctx.account_id, key.symbol),
            ctx.operator_max_leverage,
        )
    else:
        leverage = await _resolve_legacy_leverage(ctx, key.symbol, master_pos)

    occupied_lev, occupied_mode, has_open = _occupied_symbol_leverage(ctx.actual, key.symbol)
    is_isolated_occupied = (
        has_open
        and occupied_lev is not None
        and occupied_lev > 0
        and (
            occupied_mode == "ISOLATED"
            or (occupied_mode is None and master_margin_type == "ISOLATED")
        )
    )
    if has_open and occupied_lev is not None and occupied_lev > 0:
        if leverage is not None:
            leverage = min(leverage, occupied_lev)
        elif is_isolated_occupied:
            leverage = occupied_lev

    if master_margin_type == "ISOLATED" and expected < (
        Decimal(2) * abs(expected - master_stop) * (1 + ctx.fee_buffer)
    ):
        return None, await ctx.skip_record(key, SkipReason.INSUFFICIENT_MARGIN)

    leverage = entry_leverage_for_stop(
        expected,
        master_stop,
        ctx.policy,
        leverage,
        liquidation_buffer_pct=ctx.liquidation_buffer_pct,
        operator_max_leverage=ctx.operator_max_leverage,
        fee_buffer=ctx.fee_buffer,
        margin_type=master_margin_type,
    )
    if is_isolated_occupied and occupied_lev is not None:
        # AsterDex rejects leverage downshifts on occupied ISOLATED symbols (-4161).
        # Never emit a SET_LEVERAGE downshift prerequisite: keep occupied_lev when
        # safe under stop/liquidation/collateral/operator ceilings, else fail closed.
        safe_occupied = entry_leverage_for_stop(
            expected,
            master_stop,
            ctx.policy,
            occupied_lev,
            liquidation_buffer_pct=ctx.liquidation_buffer_pct,
            operator_max_leverage=ctx.operator_max_leverage,
            fee_buffer=ctx.fee_buffer,
            margin_type="ISOLATED",
        )
        if safe_occupied is None or safe_occupied < occupied_lev:
            return None, await ctx.skip_record(key, SkipReason.INSUFFICIENT_MARGIN)
        leverage = occupied_lev
    decision = entry_quantity(
        ctx.policy,
        ctx.actual.available_usdt,
        expected,
        master_stop,
        filters_for(ctx.filters_by_symbol, key.symbol),
        ctx.fee_buffer,
        leverage=leverage,
    )
    if decision.reason is not None:
        log.debug(
            "entry skip %s %s: eq=%s entry=%s stop=%s reason=%s",
            ctx.account_id,
            key.symbol,
            ctx.actual.available_usdt,
            expected,
            master_stop,
            decision.reason,
        )
        return None, await ctx.skip_record(key, decision.reason)

    qty = decision.qty if master_pos.qty > 0 else -decision.qty
    return (
        TargetPosition(
            key=key,
            qty=qty,
            stop_price=master_stop,
            tp_price=master_tp,
            stop_type=master_stop_type,
            tp_type=master_tp_type,
            leverage=leverage,
            margin_type=master_margin_type,
        ),
        None,
    )


async def _compute_existing_leg_target(
    ctx: TargetBuildContext,
    key: PositionKey,
    master_pos: PositionState,
    follower_pos: PositionState,
    master_margin_type: str | None,
    follower_margin_type: str | None,
) -> tuple[TargetPosition, list[SkipRecord]]:
    skips: list[SkipRecord] = []
    master_qty = master_pos.qty
    filters = filters_for(ctx.filters_by_symbol, key.symbol)
    master_stop, master_tp = _quantized_master_protections(master_pos, filters)
    master_stop_type = master_pos.stop.type if master_pos.stop else "STOP_MARKET"
    master_tp_type = master_pos.take_profit.type if master_pos.take_profit else "TAKE_PROFIT_MARKET"
    current = follower_pos.qty
    current_abs = abs(current)
    venue_mark = _venue_mark_price(ctx, key, follower_pos)
    eff_stop, _ = effective_stop(master_pos, master_stop, follower_pos, venue_mark_price=venue_mark)
    cap_stop = eff_stop if eff_stop is not None else Decimal(0)
    cap = post_fill_cap(
        ctx.policy,
        ctx.actual.available_usdt,
        follower_pos.entry_price,
        cap_stop,
        filters,
        ctx.fee_buffer,
    )

    if key.pos_side == PosSide.BOTH and current * master_qty <= 0:
        return (
            TargetPosition(
                key=key,
                qty=Decimal(0),
                stop_price=None,
                tp_price=None,
                leverage=follower_pos.leverage,
                hold_flat_until_episode_end=False,
                zero_reason=ZeroReason.FLIP_CLOSE,
            ),
            skips,
        )

    if ctx.sizing_mode == "deposit_share":
        return await _compute_existing_leg_deposit_share(
            ctx,
            key,
            master_pos,
            follower_pos,
            master_margin_type,
            follower_margin_type,
            eff_stop=eff_stop,
            filters=filters,
        )

    if eff_stop is None and current_abs > 0 and not ctx.allow_naked_positions:
        return (
            TargetPosition(
                key=key,
                qty=Decimal(0),
                stop_price=None,
                tp_price=None,
                leverage=follower_pos.leverage,
                hold_flat_until_episode_end=False,
                zero_reason=ZeroReason.SAFETY_NAKED,
            ),
            skips,
        )
    if eff_stop is not None and liquidation_violated(
        follower_pos, eff_stop, ctx.liquidation_buffer_pct
    ):
        return (
            TargetPosition(
                key=key,
                qty=Decimal(0),
                stop_price=None,
                tp_price=None,
                leverage=follower_pos.leverage,
                hold_flat_until_episode_end=False,
                zero_reason=ZeroReason.LIQUIDATION_VIOLATION,
            ),
            skips,
        )

    prev_abs = await ctx.prev_master_abs(ctx.account_id, key)
    master_abs = abs(master_qty)
    from_reduce = False
    stop_move_branch = False
    grow_requested = prev_abs is not None and master_abs > prev_abs
    grow_suppressed = False
    if grow_requested:
        if eff_stop is None:
            target_abs = current_abs
            grow_suppressed = True
        elif ctx.master_fresh:
            target_abs = cap
        else:
            target_abs = current_abs
            if cap > current_abs:
                grow_suppressed = True
    elif prev_abs is not None and master_abs < prev_abs:
        from_reduce = True
        target_abs = scaled_reduce(current_abs, prev_abs, master_abs, filters)
    elif master_stop != (follower_pos.stop.stop_price if follower_pos.stop is not None else None):
        if eff_stop is None and ctx.allow_naked_positions:
            target_abs = current_abs
        else:
            cap_moved = post_fill_cap(
                ctx.policy,
                ctx.actual.available_usdt,
                follower_pos.entry_price,
                cap_stop,
                filters,
                ctx.fee_buffer,
            )
            target_abs = min(current_abs, max(cap_moved, Decimal(0)))
            stop_move_branch = True
    else:
        reference = prev_abs if prev_abs else master_abs
        from_reduce = True
        target_abs = scaled_reduce(current_abs, reference, master_abs, filters)

    if not ctx.entries_allowed and target_abs > current_abs:
        target_abs = current_abs
        if grow_requested:
            grow_suppressed = True
    if target_abs > current_abs and (
        master_margin_type is None or follower_margin_type != master_margin_type
    ):
        skips.append(
            await ctx.skip_record(
                key,
                SkipReason.MARGIN_TYPE_UNKNOWN
                if master_margin_type is None
                else SkipReason.MARGIN_TYPE_MISMATCH,
            )
        )
        target_abs = current_abs
        if grow_requested:
            grow_suppressed = True
    if (
        ctx.leverage is not None
        and target_abs > current_abs
        and not ctx.leverage.is_ready(ctx.account_id, key.symbol)
    ):
        ctx.leverage.request_prepare(ctx.account_id, key.symbol)
        target_abs = current_abs
        if grow_requested:
            grow_suppressed = True

    pre_cap_dust = target_abs == 0 and current_abs > 0 and from_reduce
    if eff_stop is not None and cap < current_abs and ctx.master_fresh:
        target_abs = min(target_abs, cap)
    if target_abs == 0 and current_abs > 0:
        if pre_cap_dust:
            zero_reason: ZeroReason | None = ZeroReason.PROPORTIONAL_REDUCTION_DUST
            dust_flat = True
        elif stop_move_branch:
            zero_reason = ZeroReason.STOP_MOVE
            dust_flat = False
        else:
            zero_reason = ZeroReason.RISK_CAP
            dust_flat = False
    else:
        zero_reason = None
        dust_flat = False

    target_stop, target_stop_type = target_stop_for_existing(
        master_pos,
        master_stop,
        master_stop_type,
        follower_pos,
        allow_naked=ctx.allow_naked_positions,
        venue_mark_price=venue_mark,
    )
    leverage: int | None = follower_pos.leverage
    if target_abs > current_abs:
        if ctx.leverage is not None:
            confirmed = ctx.leverage.confirmed(ctx.account_id, key.symbol)
            if confirmed is not None:
                capped = apply_operator_cap(confirmed, ctx.operator_max_leverage)
                leverage = capped if capped is not None else confirmed
        else:
            leverage = await _resolve_legacy_leverage(ctx, key.symbol, master_pos)
        if master_margin_type == "ISOLATED":
            expected = (
                follower_pos.mark_price
                if follower_pos.mark_price > 0
                else master_pos.mark_price
                if master_pos.mark_price > 0
                else follower_pos.entry_price
            )
            stop = target_stop
            if stop is None or min(expected, follower_pos.entry_price) < (
                Decimal(2)
                * max(abs(expected - stop), abs(follower_pos.entry_price - stop))
                * (1 + ctx.fee_buffer)
            ):
                target_abs = current_abs
                if grow_requested:
                    grow_suppressed = True
                skips.append(await ctx.skip_record(key, SkipReason.INSUFFICIENT_MARGIN))
            else:
                lev_expected = entry_leverage_for_stop(
                    expected,
                    stop,
                    ctx.policy,
                    leverage,
                    liquidation_buffer_pct=ctx.liquidation_buffer_pct,
                    operator_max_leverage=ctx.operator_max_leverage,
                    fee_buffer=ctx.fee_buffer,
                    margin_type=master_margin_type,
                )
                lev_entry = entry_leverage_for_stop(
                    follower_pos.entry_price,
                    stop,
                    ctx.policy,
                    leverage,
                    liquidation_buffer_pct=ctx.liquidation_buffer_pct,
                    operator_max_leverage=ctx.operator_max_leverage,
                    fee_buffer=ctx.fee_buffer,
                    margin_type=master_margin_type,
                )
                if lev_expected is not None and lev_entry is not None:
                    leverage = min(lev_expected, lev_entry)

    qty = target_abs if master_qty > 0 else -target_abs
    return (
        TargetPosition(
            key=key,
            qty=qty,
            stop_price=target_stop,
            tp_price=master_tp,
            stop_type=target_stop_type,
            tp_type=master_tp_type,
            leverage=leverage,
            hold_flat_until_episode_end=dust_flat,
            zero_reason=zero_reason,
            margin_type=master_margin_type,
            preserve_master_ref=grow_suppressed,
            allow_naked=ctx.allow_naked_positions,
        ),
        skips,
    )


async def _compute_existing_leg_deposit_share(
    ctx: TargetBuildContext,
    key: PositionKey,
    master_pos: PositionState,
    follower_pos: PositionState,
    master_margin_type: str | None,
    follower_margin_type: str | None,
    *,
    eff_stop: Decimal | None,
    filters: SymbolFilters,
) -> tuple[TargetPosition, list[SkipRecord]]:
    skips: list[SkipRecord] = []
    master_qty = master_pos.qty
    master_stop, master_tp = _quantized_master_protections(master_pos, filters)
    master_stop_type = master_pos.stop.type if master_pos.stop else "STOP_MARKET"
    master_tp_type = master_pos.take_profit.type if master_pos.take_profit else "TAKE_PROFIT_MARKET"
    current_abs = abs(follower_pos.qty)
    venue_mark = _venue_mark_price(ctx, key, follower_pos)

    if eff_stop is None and current_abs > 0 and not ctx.allow_naked_positions:
        return (
            TargetPosition(
                key=key,
                qty=Decimal(0),
                stop_price=None,
                tp_price=None,
                leverage=follower_pos.leverage,
                hold_flat_until_episode_end=False,
                zero_reason=ZeroReason.SAFETY_NAKED,
            ),
            skips,
        )

    prev_abs = await ctx.prev_master_abs(ctx.account_id, key)
    master_abs = abs(master_qty)
    grow_requested = prev_abs is not None and master_abs > prev_abs
    grow_suppressed = False
    target_abs = current_abs
    leverage = follower_pos.leverage
    target_isolated_margin: Decimal | None = None
    zero_reason: ZeroReason | None = None
    dust_flat = False

    actual_collateral = isolated_collateral(follower_pos)

    if grow_requested and not ctx.margin_sync_only:
        if not ctx.master_fresh or not ctx.master.stream_is_live or not ctx.entries_allowed:
            grow_suppressed = True
        elif master_margin_type is None or follower_margin_type != master_margin_type:
            skips.append(
                await ctx.skip_record(
                    key,
                    SkipReason.MARGIN_TYPE_UNKNOWN
                    if master_margin_type is None
                    else SkipReason.MARGIN_TYPE_MISMATCH,
                )
            )
            grow_suppressed = True
        else:
            share = resolve_deposit_share(ctx.master, master_pos)
            actual_lev, venue_max = await _resolve_deposit_share_leverage(
                ctx, key.symbol, master_pos
            )
            if actual_lev is None:
                skips.append(await ctx.skip_record(key, SkipReason.LEVERAGE_NOT_READY))
                grow_suppressed = True
            elif share is None:
                grow_suppressed = True
            else:
                actual_lev = _effective_deposit_share_symbol_leverage(
                    ctx, key, actual_lev, master_margin_type=master_margin_type
                )
                clamped_share = min(share, Decimal("1"))
                ref_price = (
                    master_pos.mark_price
                    if master_pos.mark_price > 0
                    else (
                        follower_pos.mark_price
                        if follower_pos.mark_price > 0
                        else follower_pos.entry_price
                    )
                )
                existing_collateral = (
                    actual_collateral
                    if (
                        follower_pos.margin_type == "ISOLATED"
                        and actual_collateral is not None
                        and actual_collateral > 0
                    )
                    else current_abs
                    * max(follower_pos.entry_price, ref_price)
                    / Decimal(max(1, follower_pos.leverage))
                )
                budget = (
                    ctx.remaining_margin_budget
                    if ctx.remaining_margin_budget is not None
                    else max(Decimal(0), ctx.actual.available_usdt * ctx.deposit_share_margin_cap)
                )
                desired_leverage = (
                    master_pos.leverage if master_pos.leverage > 0 else ctx.policy.max_leverage
                )
                leader_collateral_grow = isolated_collateral(master_pos)

                def _size_scale_in(lev: int, vmax: int | None) -> tuple[QtyDecision, Decimal]:
                    req_per_unit = _parity_margin_per_unit(
                        master_pos,
                        expected_price=ref_price,
                        actual_leverage=lev,
                        desired_leverage=desired_leverage,
                        master_margin_type=master_margin_type,
                    )
                    if (
                        leader_collateral_grow is not None
                        and leader_collateral_grow > 0
                        and ctx.master.equity_usdt is not None
                        and ctx.master.equity_usdt > 0
                        and desired_leverage > 0
                        and master_abs > 0
                    ):
                        sizing_lev = min(lev, desired_leverage)
                        desired_total = floor_to_step(
                            (master_abs * follower_equity_usdt(ctx.actual) * Decimal(sizing_lev))
                            / (ctx.master.equity_usdt * Decimal(desired_leverage)),
                            filters.step_size,
                        )
                        wanted_delta = floor_to_step(
                            max(Decimal(0), desired_total - current_abs),
                            filters.step_size,
                        )
                        max_affordable = (
                            floor_to_step(
                                max(Decimal(0), budget) / req_per_unit,
                                filters.step_size,
                            )
                            if req_per_unit > 0
                            else Decimal(0)
                        )
                        delta_qty = min(wanted_delta, max_affordable)
                        if filters.market_max_qty > 0:
                            rem_cap = max(Decimal(0), filters.market_max_qty - current_abs)
                            delta_qty = min(delta_qty, floor_to_step(rem_cap, filters.step_size))
                        if delta_qty < filters.min_qty:
                            return (
                                QtyDecision(
                                    None,
                                    SkipReason.INSUFFICIENT_MARGIN
                                    if wanted_delta >= filters.min_qty
                                    and max_affordable < wanted_delta
                                    else SkipReason.BELOW_MIN_QTY,
                                ),
                                req_per_unit,
                            )
                        if ref_price > 0 and delta_qty * ref_price < filters.min_notional:
                            return (
                                QtyDecision(
                                    None,
                                    SkipReason.INSUFFICIENT_MARGIN
                                    if max_affordable < wanted_delta
                                    else SkipReason.BELOW_MIN_NOTIONAL,
                                ),
                                req_per_unit,
                            )
                        return QtyDecision(delta_qty, None), req_per_unit
                    effective_vmax = min(vmax, lev) if vmax is not None else lev
                    return (
                        deposit_share_scale_in_delta(
                            follower_equity_usdt(ctx.actual),
                            budget,
                            clamped_share,
                            ref_price,
                            desired_leverage,
                            filters,
                            current_qty_abs=current_abs,
                            existing_collateral_usdt=existing_collateral,
                            venue_max_leverage=effective_vmax,
                            operator_max_leverage=ctx.operator_max_leverage,
                            margin_cap=Decimal(1),
                        ),
                        req_per_unit,
                    )

                occupied_lev, occupied_mode, has_open = _occupied_symbol_leverage(
                    ctx.actual, key.symbol
                )
                is_isolated_occupied = (
                    has_open
                    and occupied_lev is not None
                    and occupied_lev > 0
                    and (
                        occupied_mode == "ISOLATED"
                        or (occupied_mode is None and master_margin_type == "ISOLATED")
                    )
                )
                decision, req_margin_per_unit = _size_scale_in(actual_lev, venue_max)
                if decision.qty is not None and ref_price > 0:
                    existing_notional = _occupied_symbol_notional(ctx.actual, key.symbol, ref_price)
                    total_notional = existing_notional + decision.qty * ref_price
                    notional_lev, notional_vmax = await _resolve_deposit_share_leverage(
                        ctx, key.symbol, master_pos, notional=total_notional
                    )
                    if notional_lev is not None:
                        eff_notional_lev = _effective_deposit_share_symbol_leverage(
                            ctx, key, notional_lev, master_margin_type=master_margin_type
                        )
                        if eff_notional_lev < actual_lev:
                            actual_lev = eff_notional_lev
                            venue_max = (
                                eff_notional_lev
                                if is_isolated_occupied
                                and notional_vmax is not None
                                and notional_vmax < eff_notional_lev
                                else notional_vmax
                            )
                            decision, req_margin_per_unit = _size_scale_in(actual_lev, venue_max)
                            if decision.qty is not None:
                                total_notional = existing_notional + decision.qty * ref_price
                                _, notional_vmax = await _resolve_deposit_share_leverage(
                                    ctx, key.symbol, master_pos, notional=total_notional
                                )
                    if (
                        decision.qty is not None
                        and is_isolated_occupied
                        and notional_vmax is not None
                        and notional_vmax < actual_lev
                    ):
                        capped_qty = await _cap_qty_to_isolated_bracket(
                            ctx,
                            key.symbol,
                            master_pos,
                            occupied_lev=actual_lev,
                            existing_notional=existing_notional,
                            wanted_qty=decision.qty,
                            price=ref_price,
                            filters=filters,
                        )
                        if (
                            capped_qty < filters.min_qty
                            or capped_qty * ref_price < filters.min_notional
                        ):
                            decision = QtyDecision(None, SkipReason.INSUFFICIENT_MARGIN)
                        else:
                            decision = QtyDecision(capped_qty, None)
                if decision.qty is not None:
                    target_abs = current_abs + decision.qty
                    leverage = actual_lev
                    added_margin = decision.qty * req_margin_per_unit
                    if ctx.remaining_margin_budget is not None:
                        ctx.remaining_margin_budget = max(
                            Decimal(0), ctx.remaining_margin_budget - added_margin
                        )
                else:
                    # Any swallowed scale-in (BELOW_MIN_QTY, BELOW_MIN_NOTIONAL,
                    # INSUFFICIENT_MARGIN, etc.) MUST preserve master_ref_abs so a
                    # subsequent trim back does not falsely shrink or zero the follower.
                    grow_suppressed = True
                    if decision.reason == SkipReason.INSUFFICIENT_MARGIN:
                        skips.append(await ctx.skip_record(key, SkipReason.INSUFFICIENT_MARGIN))
    elif not ctx.margin_sync_only and prev_abs is not None and master_abs < prev_abs:
        target_abs = scaled_reduce(current_abs, prev_abs, master_abs, filters)
        if target_abs == 0 and current_abs > 0:
            zero_reason = ZeroReason.PROPORTIONAL_REDUCTION_DUST
            dust_flat = True
    else:
        target_abs = current_abs
        if (
            follower_pos.margin_type == "ISOLATED"
            and master_margin_type == "ISOLATED"
            and actual_collateral is not None
            and ctx.master_fresh
        ):
            share = resolve_deposit_share(ctx.master, master_pos)
            if share is not None and share > 0:
                clamped_share = min(share, Decimal("1"))
                follower_base_margin = (
                    current_abs * follower_pos.entry_price / Decimal(max(1, follower_pos.leverage))
                    if follower_pos.entry_price > 0
                    else actual_collateral
                )
                share_target = follower_equity_usdt(ctx.actual) * clamped_share
                leader_collateral = isolated_collateral(master_pos)
                leader_base = (
                    abs(master_pos.qty) * master_pos.entry_price / Decimal(master_pos.leverage)
                    if master_pos.entry_price > 0 and master_pos.leverage > 0
                    else None
                )
                entry_offset = Decimal(0)
                if master_pos.entry_price > 0 and follower_pos.entry_price > 0:
                    side_sign = Decimal(-1) if is_short_leg(master_pos) else Decimal(1)
                    entry_offset = max(
                        Decimal(0),
                        side_sign
                        * current_abs
                        * (follower_pos.entry_price - master_pos.entry_price),
                    )
                if (
                    leader_collateral is not None
                    and leader_collateral > 0
                    and leader_base is not None
                    and leader_base > 0
                ):
                    if follower_pos.leverage >= master_pos.leverage and abs(master_pos.qty) > 0:
                        # Exact static liquidation-parity collateral per contract plus
                        # entry-price offset compensation (zero mark/uPnL tick jitter).
                        # Applies both on equal leverage and when the leader lowers
                        # nominal leverage mid-trade while keeping isolated collateral.
                        desired_margin = (current_abs * leader_collateral) / abs(
                            master_pos.qty
                        ) + entry_offset
                    else:
                        leader_factor = max(Decimal(1), leader_collateral / leader_base)
                        factor_target = follower_base_margin * leader_factor + entry_offset
                        if factor_target > actual_collateral:
                            desired_margin = max(
                                actual_collateral,
                                min(factor_target, share_target + entry_offset),
                            )
                        elif factor_target < actual_collateral:
                            desired_margin = factor_target
                        else:
                            desired_margin = actual_collateral
                else:
                    desired_margin = share_target + entry_offset
                    implied_collateral = (
                        ctx.master.equity_usdt * clamped_share
                        if ctx.master.equity_usdt is not None and ctx.master.equity_usdt > 0
                        else None
                    )
                    if (
                        implied_collateral is not None
                        and leader_base is not None
                        and leader_base > 0
                        and abs(implied_collateral - leader_base)
                        <= max(Decimal("0.05"), leader_base * Decimal("0.01"))
                    ):
                        # Leader's implied collateral equals its base initial margin:
                        # no genuine margin top-up occurred (pure PnL/equity-ratio drift).
                        desired_margin = follower_base_margin + entry_offset
                    elif entry_offset == 0:
                        step_slack = (
                            filters.step_size
                            * max(follower_pos.entry_price, follower_pos.mark_price)
                            / Decimal(max(1, follower_pos.leverage))
                        )
                        if (
                            abs(actual_collateral - follower_base_margin) <= Decimal("0.02")
                            and Decimal(0) < desired_margin - actual_collateral <= step_slack
                        ):
                            desired_margin = actual_collateral

                raw_delta = desired_margin - actual_collateral
                sync_min_delta = effective_margin_sync_min_delta(
                    ctx.margin_sync_min_delta_usdt, actual_collateral
                )
                if raw_delta > 0 and ctx.entries_allowed and ctx.master.stream_is_live:
                    budget = (
                        ctx.remaining_margin_budget
                        if ctx.remaining_margin_budget is not None
                        else max(
                            Decimal(0), ctx.actual.available_usdt * ctx.deposit_share_margin_cap
                        )
                    )
                    addable = floor_to_step(min(raw_delta, budget), Decimal("0.01"))
                    if addable >= sync_min_delta:
                        target_isolated_margin = actual_collateral + addable
                        if ctx.remaining_margin_budget is not None:
                            ctx.remaining_margin_budget = max(
                                Decimal(0), ctx.remaining_margin_budget - addable
                            )
                elif raw_delta < 0:
                    base_price = max(follower_pos.entry_price, follower_pos.mark_price)
                    notional = current_abs * base_price if base_price > 0 else Decimal(0)
                    initial_margin = (
                        notional / Decimal(max(1, follower_pos.leverage))
                        if base_price > 0
                        else actual_collateral
                    )
                    unpnl_loss = max(Decimal(0), -follower_pos.unrealized_profit)
                    cushion = isolated_margin_reduce_cushion(
                        initial_margin, notional, ctx.fee_buffer
                    )
                    safe_floor = initial_margin + unpnl_loss + cushion
                    safe_target = max(desired_margin, safe_floor)
                    reducible = floor_to_step(
                        max(Decimal(0), actual_collateral - safe_target),
                        Decimal("0.01"),
                    )
                    if reducible >= sync_min_delta:
                        target_isolated_margin = actual_collateral - reducible

    # In Deposit Share 1:1 mode we mirror the leader's position rather than flattening
    # when cross-venue liquidation math sits closer than the leader's stop (matching
    # post_execution.py and coordinator._notify_deposit_share_liquidation_beyond_stop).
    target_stop, target_stop_type = target_stop_for_existing(
        master_pos,
        master_stop,
        master_stop_type,
        follower_pos,
        allow_naked=ctx.allow_naked_positions,
        venue_mark_price=venue_mark,
    )
    qty = -target_abs if is_short_leg(master_pos) else target_abs
    return (
        TargetPosition(
            key=key,
            qty=qty,
            stop_price=target_stop,
            tp_price=master_tp,
            stop_type=target_stop_type,
            tp_type=master_tp_type,
            leverage=leverage,
            hold_flat_until_episode_end=dust_flat,
            zero_reason=zero_reason,
            margin_type=master_margin_type,
            preserve_master_ref=grow_suppressed,
            target_isolated_margin=target_isolated_margin,
            allow_naked=ctx.allow_naked_positions,
        ),
        skips,
    )


async def build_targets(ctx: TargetBuildContext) -> tuple[list[TargetPosition], list[SkipRecord]]:
    """Build per-symbol desired targets and skip records for one follower."""
    initial_budget = ctx.remaining_margin_budget
    if ctx.sizing_mode == "deposit_share" and ctx.remaining_margin_budget is None:
        ctx.remaining_margin_budget = max(
            Decimal(0), ctx.actual.available_usdt * ctx.deposit_share_margin_cap
        )
    targets = [] if ctx.margin_sync_only else _build_master_closed_targets(ctx)
    skips: list[SkipRecord] = []
    modes = authoritative_master_modes(
        ctx.master,
        ctx.whitelist,
        allow_dynamic_symbols=ctx.allow_dynamic_symbols,
        filters_by_symbol=ctx.filters_by_symbol,
    )

    ordered_master = sorted(
        ctx.master.positions.items(),
        key=lambda item: (item[0].symbol, item[0].pos_side.value),
    )
    active_master_entries: list[tuple[PositionKey, PositionState, PositionState | None]] = []
    for key, master_pos in ordered_master:
        if not symbol_allowed(
            key.symbol,
            ctx.whitelist,
            ctx.filters_by_symbol,
            allow_dynamic_symbols=ctx.allow_dynamic_symbols,
        ):
            log.debug("symbol %s not admitted - skipped", key.symbol)
            continue
        if master_pos.qty == 0:
            continue

        follower_pos = ctx.actual.positions.get(key)
        latched = await _check_episode_latches(ctx, key, follower_pos)
        if latched is not None:
            target, skip = latched
            targets.append(target)
            skips.append(skip)
            continue
        active_master_entries.append((key, master_pos, follower_pos))

    repass_allowed = ctx.symbol_master_min_leverage is None
    if ctx.sizing_mode == "deposit_share" and ctx.symbol_master_min_leverage is None:
        levs_by_symbol: dict[str, list[int]] = {}
        for key, master_pos, _ in active_master_entries:
            desired = master_pos.leverage if master_pos.leverage > 0 else ctx.policy.max_leverage
            if desired > 0:
                levs_by_symbol.setdefault(key.symbol, []).append(desired)
        ctx.symbol_master_min_leverage = {
            sym: min(levs) for sym, levs in levs_by_symbol.items() if len(levs) > 1
        }

    for key, master_pos, follower_pos in active_master_entries:
        master_margin_type = modes.get(key.symbol)
        follower_margin_type = ctx.actual.symbol_margin_types.get(key.symbol)
        if follower_pos is None or follower_pos.qty == 0:
            if ctx.margin_sync_only:
                continue
            entry_target, entry_skip = await _compute_fresh_entry_target(
                ctx, key, master_pos, follower_pos, master_margin_type, follower_margin_type
            )
            if entry_target is not None:
                targets.append(entry_target)
            if entry_skip is not None:
                skips.append(entry_skip)
            continue

        leg_target, leg_skips = await _compute_existing_leg_target(
            ctx, key, master_pos, follower_pos, master_margin_type, follower_margin_type
        )
        targets.append(leg_target)
        skips.extend(leg_skips)

    if ctx.sizing_mode == "deposit_share" and repass_allowed and not ctx.margin_sync_only:
        emitted_levs: dict[str, set[int]] = {}
        for t in targets:
            if t.qty != 0 and t.leverage > 0:
                emitted_levs.setdefault(t.key.symbol, set()).add(t.leverage)
        mismatched = {sym: min(levs) for sym, levs in emitted_levs.items() if len(levs) > 1}
        if mismatched:
            merged_ceilings = dict(ctx.symbol_master_min_leverage or {})
            for sym, min_lev in mismatched.items():
                merged_ceilings[sym] = min(merged_ceilings.get(sym, min_lev), min_lev)
            ctx.symbol_master_min_leverage = merged_ceilings
            ctx.remaining_margin_budget = initial_budget
            return await build_targets(ctx)

    if ctx.max_total_risk_pct is not None and ctx.sizing_mode != "deposit_share":
        from copytradeaster.risk.account_budget import reserve_account_budget

        targets = reserve_account_budget(
            ctx.actual,
            targets,
            ctx.master.positions,
            ctx.filters_by_symbol,
            max_total_risk_pct=ctx.max_total_risk_pct,
            fee_buffer_pct=ctx.fee_buffer,
        )
    return targets, skips


__all__ = [
    "LIQUIDATION_MMR_CUSHION",
    "SkipRecord",
    "TargetBuildContext",
    "apply_operator_cap",
    "authoritative_master_modes",
    "build_targets",
    "effective_stop",
    "entry_leverage_for_stop",
    "filters_for",
    "follower_equity_usdt",
    "is_short_leg",
    "liquidation_violated",
    "resolve_deposit_share",
    "stop_usable",
    "symbol_allowed",
    "target_stop_for_existing",
]
