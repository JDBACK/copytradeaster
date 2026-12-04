"""Deposit Share 1:1 entry sizing, scale-in, bracket capping, and isolated-margin parity."""

from __future__ import annotations

from collections.abc import Callable
from decimal import Decimal
from typing import TYPE_CHECKING

from copytradeaster.domain import models as dm
from copytradeaster.logging_utils import get_logger
from copytradeaster.risk import engine as _re
from copytradeaster.trading import target_guards as _tg
from copytradeaster.trading.leverage import LeverageManager

if TYPE_CHECKING:
    from copytradeaster.trading.target_builder import SkipRecord, TargetBuildContext

log = get_logger(__name__)
_SR, _ZR, _ZERO = dm.SkipReason, dm.ZeroReason, Decimal(0)


def _is_isolated_occupied(
    ctx: TargetBuildContext, symbol: str, master_mode: str | None
) -> tuple[int | None, bool]:
    occ_lev, occ_mode, has_open = _tg.occupied_symbol_leverage(ctx.actual, symbol)
    is_iso = (
        has_open
        and occ_lev is not None
        and occ_lev > 0
        and (occ_mode == "ISOLATED" or (occ_mode is None and master_mode == "ISOLATED"))
    )
    return occ_lev, is_iso


def effective_deposit_share_symbol_leverage(
    ctx: TargetBuildContext,
    key: dm.PositionKey,
    resolved_lev: int,
    *,
    master_margin_type: str | None,
) -> int:
    """Align Deposit Share leverage with live exchange per-symbol and ISOLATED constraints."""
    occ_lev, occ_mode, has_open = _tg.occupied_symbol_leverage(ctx.actual, key.symbol)
    if has_open and occ_lev is not None and occ_lev > 0:
        has_opp = any(
            p.qty != 0 and p.key.symbol == key.symbol and p.key != key
            for p in ctx.actual.positions.values()
        )
        is_iso = occ_mode == "ISOLATED" or (occ_mode is None and master_margin_type == "ISOLATED")
        eff = min(resolved_lev, occ_lev) if has_opp else resolved_lev
        return max(eff, occ_lev) if is_iso else eff
    if (
        ctx.symbol_master_min_leverage is not None
        and (smin := ctx.symbol_master_min_leverage.get(key.symbol)) is not None
        and smin > 0
    ):
        return min(resolved_lev, smin)
    return resolved_lev


async def resolve_deposit_share_leverage(
    ctx: TargetBuildContext,
    symbol: str,
    master_pos: dm.PositionState,
    *,
    notional: Decimal | None = None,
) -> tuple[int | None, int | None]:
    """Resolve actual leverage (clamped to notional-tier venue/operator max) for Deposit Share."""
    desired = master_pos.leverage if master_pos.leverage > 0 else ctx.policy.max_leverage
    vmax: int | None = None
    if ctx.leverage is not None:
        if callable(ensure := getattr(ctx.leverage, "ensure_symbol_max_leverage", None)):
            if notional is not None and isinstance(ctx.leverage, LeverageManager):
                vmax = await ensure(symbol, notional=notional)
            else:
                try:
                    vmax = await (
                        ensure(symbol, notional=notional)
                        if notional is not None
                        else ensure(symbol)
                    )
                except TypeError:
                    vmax = await ensure(symbol)
        elif hasattr(ctx.leverage, "venue_max"):
            try:
                vmax = (
                    ctx.leverage.venue_max(symbol, notional=notional)
                    if notional is not None
                    else ctx.leverage.venue_max(symbol)
                )
            except TypeError:
                vmax = ctx.leverage.venue_max(symbol)
        if vmax is None and ctx.leverage.is_ready(ctx.account_id, symbol):
            vmax = ctx.leverage.confirmed(ctx.account_id, symbol)
        if vmax is None:
            ctx.leverage.request_prepare(ctx.account_id, symbol)
            return None, None
    elif ctx.client is not None and callable(resolver := getattr(ctx.client, "max_leverage", None)):
        val = await resolver(ctx.account_id, symbol)
        if type(val) is not int or val <= 0:
            raise ValueError("invalid exchange maximum leverage")
        vmax = val
    actual = _re.effective_deposit_share_leverage(
        desired, venue_max_leverage=vmax, operator_max_leverage=ctx.operator_max_leverage
    )
    return actual, vmax


async def cap_qty_to_isolated_bracket(
    ctx: TargetBuildContext,
    symbol: str,
    master_pos: dm.PositionState,
    *,
    occupied_lev: int,
    existing_notional: Decimal,
    wanted_qty: Decimal,
    price: Decimal,
    filters: dm.SymbolFilters,
) -> Decimal:
    """Cap added qty so total symbol notional stays within the occupied ISOLATED bracket."""
    if wanted_qty <= 0 or price <= 0 or filters.step_size <= 0:
        return _ZERO
    if (
        callable(max_notl := getattr(ctx.leverage, "max_notional_for_leverage", None))
        and (cap := max_notl(symbol, occupied_lev)) is not None
    ):
        rem = max(_ZERO, cap - existing_notional)
        return min(wanted_qty, _re.floor_to_step(rem / price, filters.step_size))
    step = filters.step_size
    if (wanted_steps := int(wanted_qty // step)) <= 0:
        return _ZERO
    lo, hi = 0, wanted_steps
    while lo < hi:
        mid = (lo + hi + 1) // 2
        cand_notl = existing_notional + Decimal(mid) * step * price
        _, cand_vmax = await resolve_deposit_share_leverage(
            ctx, symbol, master_pos, notional=cand_notl
        )
        if cand_vmax is None or cand_vmax >= occupied_lev:
            lo = mid
        else:
            hi = mid - 1
    return Decimal(lo) * step


async def _refine_for_notional_bracket(
    ctx: TargetBuildContext,
    key: dm.PositionKey,
    mpos: dm.PositionState,
    master_mode: str | None,
    *,
    actual_lev: int,
    venue_max: int | None,
    price: Decimal,
    filters: dm.SymbolFilters,
    size_fn: Callable[[int, int | None], tuple[dm.QtyDecision, Decimal]],
) -> tuple[dm.QtyDecision, int, Decimal]:
    _, is_iso = _is_isolated_occupied(ctx, key.symbol, master_mode)
    dec, req_per_unit = size_fn(actual_lev, venue_max)
    if dec.qty is None or price <= 0:
        return dec, actual_lev, req_per_unit
    existing_notl = _tg.occupied_symbol_notional(ctx.actual, key.symbol, price)
    est_notl = existing_notl + dec.qty * price
    n_lev, n_vmax = await resolve_deposit_share_leverage(ctx, key.symbol, mpos, notional=est_notl)
    if n_lev is not None:
        eff_n_lev = effective_deposit_share_symbol_leverage(
            ctx, key, n_lev, master_margin_type=master_mode
        )
        if eff_n_lev < actual_lev:
            actual_lev = eff_n_lev
            vmax_adj = eff_n_lev if is_iso and n_vmax is not None and n_vmax < eff_n_lev else n_vmax
            dec, req_per_unit = size_fn(actual_lev, vmax_adj)
            if dec.qty is not None:
                est_notl = existing_notl + dec.qty * price
                _, n_vmax = await resolve_deposit_share_leverage(
                    ctx, key.symbol, mpos, notional=est_notl
                )
    if dec.qty is not None and is_iso and n_vmax is not None and n_vmax < actual_lev:
        capped = await cap_qty_to_isolated_bracket(
            ctx,
            key.symbol,
            mpos,
            occupied_lev=actual_lev,
            existing_notional=existing_notl,
            wanted_qty=dec.qty,
            price=price,
            filters=filters,
        )
        if capped < filters.min_qty or capped * price < filters.min_notional:
            dec = dm.QtyDecision(None, _SR.INSUFFICIENT_MARGIN)
        else:
            dec = dm.QtyDecision(capped, None)
    return dec, actual_lev, req_per_unit


def _budget(ctx: TargetBuildContext) -> Decimal:
    if ctx.remaining_margin_budget is not None:
        return ctx.remaining_margin_budget
    return max(_ZERO, ctx.actual.available_usdt * ctx.deposit_share_margin_cap)


def _spend_budget(ctx: TargetBuildContext, spent: Decimal) -> None:
    if ctx.remaining_margin_budget is not None:
        ctx.remaining_margin_budget = max(_ZERO, ctx.remaining_margin_budget - spent)


async def compute_fresh_entry_deposit_share(
    ctx: TargetBuildContext,
    key: dm.PositionKey,
    mpos: dm.PositionState,
    master_mode: str | None,
    *,
    has_usable_stop: bool,
    mstop: Decimal | None,
    mtp: Decimal | None,
    mst: str,
    mtt: str,
    filters: dm.SymbolFilters,
) -> tuple[dm.TargetPosition | None, SkipRecord | None]:
    if not has_usable_stop and not ctx.allow_naked_positions:
        return None, await ctx.skip_record(key, _SR.NO_STOP)
    target_stop = mstop if has_usable_stop else None
    exp = mpos.mark_price if mpos.mark_price > 0 else mpos.entry_price
    if (
        mpos.entry_price > 0
        and exp > 0
        and _re.deviation_exceeded(mpos.entry_price, exp, ctx.policy)
    ):
        return None, await ctx.skip_record(key, _SR.ENTRY_DEVIATION)
    if not ctx.master_fresh or not ctx.master.stream_is_live:
        return None, await ctx.skip_record(key, _SR.STALE_MASTER)
    if await ctx.ended_by_own_protective(ctx.account_id, key):
        return None, await ctx.skip_record(key, _SR.OWN_PROTECTIVE_FILLED)
    if ctx.basis is not None and await ctx.basis.is_zero_target(
        ctx.account_id, key.symbol, key.pos_side.value
    ):
        return None, await ctx.skip_record(key, _SR.INTENTIONAL_FLAT)
    if not ctx.entries_allowed:
        return None, await ctx.skip_record(key, _SR.PAUSED)

    share, l_coll = _tg.resolve_deposit_share(ctx.master, mpos), dm.isolated_collateral(mpos)
    meq = ctx.master.equity_usdt
    if (
        share is None
        or share > Decimal(1)
        or (l_coll is not None and meq is not None and meq > 0 and l_coll > meq)
    ):
        return None, await ctx.skip_record(key, _SR.INSUFFICIENT_MARGIN)

    actual_lev, vmax = await resolve_deposit_share_leverage(ctx, key.symbol, mpos)
    if actual_lev is None:
        return None, await ctx.skip_record(key, _SR.LEVERAGE_NOT_READY)
    actual_lev = effective_deposit_share_symbol_leverage(
        ctx, key, actual_lev, master_margin_type=master_mode
    )
    budget = _budget(ctx)
    desired_lev = mpos.leverage if mpos.leverage > 0 else ctx.policy.max_leverage
    l_base = (
        abs(mpos.qty) * mpos.entry_price / Decimal(desired_lev)
        if abs(mpos.qty) > 0 and mpos.entry_price > 0 and desired_lev > 0
        else None
    )

    def _size_entry(lev: int, cur_vmax: int | None) -> tuple[dm.QtyDecision, Decimal]:
        req_unit = _tg.parity_margin_per_unit(
            mpos,
            expected_price=exp,
            actual_leverage=lev,
            desired_leverage=desired_lev,
            master_margin_type=master_mode,
        )
        if l_coll and l_coll > 0 and l_base and l_base > 0 and meq and meq > 0:
            feq = _tg.follower_equity_usdt(ctx.actual)
            if feq <= 0 or budget <= 0:
                return dm.QtyDecision(None, _SR.INSUFFICIENT_MARGIN), req_unit
            if exp <= 0:
                return dm.QtyDecision(None, _SR.BELOW_MIN_QTY), req_unit
            slev = min(lev, desired_lev)
            raw_qty = (abs(mpos.qty) * feq * Decimal(slev)) / (meq * Decimal(desired_lev))
            tgt_qty = _re.floor_to_step(raw_qty, filters.step_size)
            max_aff = (
                _re.floor_to_step(max(_ZERO, budget) / req_unit, filters.step_size)
                if req_unit > 0
                else _ZERO
            )
            qf = min(tgt_qty, max_aff)
            if filters.market_max_qty > 0 and qf > filters.market_max_qty:
                qf = _re.floor_to_step(filters.market_max_qty, filters.step_size)
            if qf < filters.min_qty:
                r = (
                    _SR.INSUFFICIENT_MARGIN
                    if tgt_qty >= filters.min_qty and max_aff < tgt_qty
                    else _SR.BELOW_MIN_QTY
                )
                return dm.QtyDecision(None, r), req_unit
            if qf * exp < filters.min_notional:
                r = _SR.INSUFFICIENT_MARGIN if max_aff < tgt_qty else _SR.BELOW_MIN_NOTIONAL
                return dm.QtyDecision(None, r), req_unit
            return dm.QtyDecision(qf, None), req_unit
        eff_vm = min(cur_vmax, lev) if cur_vmax is not None else lev
        dec = _re.deposit_share_quantity(
            _tg.follower_equity_usdt(ctx.actual),
            budget,
            share,
            exp,
            desired_lev,
            filters,
            venue_max_leverage=eff_vm,
            operator_max_leverage=ctx.operator_max_leverage,
            margin_cap=Decimal(1),
            existing_margin_usdt=_ZERO,
        )
        return dec, req_unit

    dec, actual_lev, req_unit = await _refine_for_notional_bracket(
        ctx,
        key,
        mpos,
        master_mode,
        actual_lev=actual_lev,
        venue_max=vmax,
        price=exp,
        filters=filters,
        size_fn=_size_entry,
    )
    if dec.reason is not None:
        log.debug(
            "deposit_share entry skip %s %s: reason=%s", ctx.account_id, key.symbol, dec.reason
        )
        return None, await ctx.skip_record(key, dec.reason)
    assert dec.qty is not None
    _spend_budget(ctx, dec.qty * req_unit)
    qty = -dec.qty if _tg.is_short_leg(mpos) else dec.qty
    return dm.TargetPosition(
        key,
        qty,
        target_stop,
        mtp,
        actual_lev,
        mst,
        mtt,
        margin_type=master_mode,
        allow_naked=ctx.allow_naked_positions,
    ), None
