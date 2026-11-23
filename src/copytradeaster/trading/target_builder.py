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
    RiskPolicy,
    SkipReason,
    SymbolFilters,
    TargetPosition,
    ZeroReason,
    normalize_margin_type,
)
from copytradeaster.logging_utils import get_logger
from copytradeaster.master.projector import MasterState
from copytradeaster.risk.engine import (
    deviation_exceeded,
    entry_quantity,
    post_fill_cap,
    scaled_reduce,
)
from copytradeaster.storage.repositories import SyncBasisRepo
from copytradeaster.trading.leverage import LeverageManager

log = get_logger(__name__)

LIQUIDATION_MMR_CUSHION = Decimal("0.01")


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


def stop_usable(master_pos: PositionState, stop: Decimal | None) -> bool:
    """Usable = sits on the protective side of the CURRENT market price."""
    if stop is None:
        return False
    reference = master_pos.mark_price if master_pos.mark_price > 0 else master_pos.entry_price
    if reference <= 0:
        return False
    if master_pos.qty > 0:
        return stop < reference
    return stop > reference


def effective_stop(
    master_pos: PositionState, master_stop: Decimal | None, follower_pos: PositionState
) -> tuple[Decimal | None, str]:
    """Stop level to size against: master's when usable, else the follower's own stop."""
    if stop_usable(master_pos, master_stop):
        return master_stop, master_pos.stop.type if master_pos.stop else "STOP_MARKET"
    if follower_pos.stop is not None:
        return follower_pos.stop.stop_price, follower_pos.stop.type
    return None, "STOP_MARKET"


def target_stop_for_existing(
    master_pos: PositionState,
    master_stop: Decimal | None,
    master_stop_type: str,
    follower_pos: PositionState,
) -> tuple[Decimal | None, str]:
    """Protection policy for an existing follower position (safety-first)."""
    if stop_usable(master_pos, master_stop):
        return master_stop, master_stop_type
    if follower_pos.stop is not None:
        return follower_pos.stop.stop_price, follower_pos.stop.type
    return None, master_stop_type


def authoritative_master_modes(master: MasterState, whitelist: set[str]) -> dict[str, str]:
    """Return unambiguous master margin mode per whitelisted symbol."""
    master_modes_by_symbol: dict[str, set[str | None]] = {}
    for position in master.positions.values():
        if position.key.symbol not in whitelist:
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
        if key.symbol not in ctx.whitelist:
            continue
        mpos = ctx.master.positions.get(key)
        if mpos is None or mpos.qty == 0:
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

    master_stop = master_pos.stop.stop_price if master_pos.stop else None
    master_tp = master_pos.take_profit.stop_price if master_pos.take_profit else None
    master_stop_type = master_pos.stop.type if master_pos.stop else "STOP_MARKET"
    master_tp_type = master_pos.take_profit.type if master_pos.take_profit else "TAKE_PROFIT_MARKET"

    if not stop_usable(master_pos, master_stop):
        return None, await ctx.skip_record(key, SkipReason.NO_STOP)
    assert master_stop is not None

    expected = master_pos.mark_price if master_pos.mark_price > 0 else master_pos.entry_price
    if (
        master_pos.entry_price > 0
        and expected > 0
        and deviation_exceeded(master_pos.entry_price, expected, ctx.policy)
    ):
        return None, await ctx.skip_record(key, SkipReason.ENTRY_DEVIATION)
    if not ctx.master_fresh:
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
    master_stop = master_pos.stop.stop_price if master_pos.stop else None
    master_tp = master_pos.take_profit.stop_price if master_pos.take_profit else None
    master_stop_type = master_pos.stop.type if master_pos.stop else "STOP_MARKET"
    master_tp_type = master_pos.take_profit.type if master_pos.take_profit else "TAKE_PROFIT_MARKET"
    current = follower_pos.qty
    current_abs = abs(current)
    eff_stop, _ = effective_stop(master_pos, master_stop, follower_pos)
    cap_stop = eff_stop if eff_stop is not None else Decimal(0)
    filters = filters_for(ctx.filters_by_symbol, key.symbol)
    cap = post_fill_cap(
        ctx.policy,
        ctx.actual.available_usdt,
        follower_pos.entry_price,
        cap_stop,
        filters,
        ctx.fee_buffer,
    )

    if current * master_qty <= 0:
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
    if eff_stop is None and current_abs > 0:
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
        if ctx.master_fresh:
            target_abs = cap
        else:
            target_abs = current_abs
            if cap > current_abs:
                grow_suppressed = True
    elif prev_abs is not None and master_abs < prev_abs:
        from_reduce = True
        target_abs = scaled_reduce(current_abs, prev_abs, master_abs, filters)
    elif master_stop != (follower_pos.stop.stop_price if follower_pos.stop is not None else None):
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
        master_pos, master_stop, master_stop_type, follower_pos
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
        ),
        skips,
    )


async def build_targets(ctx: TargetBuildContext) -> tuple[list[TargetPosition], list[SkipRecord]]:
    """Build per-symbol desired targets and skip records for one follower."""
    targets = _build_master_closed_targets(ctx)
    skips: list[SkipRecord] = []
    modes = authoritative_master_modes(ctx.master, ctx.whitelist)

    for key, master_pos in ctx.master.positions.items():
        if key.symbol not in ctx.whitelist:
            log.debug("symbol %s not whitelisted - skipped", key.symbol)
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

        master_margin_type = modes.get(key.symbol)
        follower_margin_type = ctx.actual.symbol_margin_types.get(key.symbol)
        if follower_pos is None or follower_pos.qty == 0:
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

    if ctx.max_total_risk_pct is not None:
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
    "liquidation_violated",
    "stop_usable",
    "target_stop_for_existing",
]
