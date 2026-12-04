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
from copytradeaster.trading.planner import effective_margin_sync_min_delta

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
    if ctx.symbol_master_min_leverage is not None:
        if (smin := ctx.symbol_master_min_leverage.get(key.symbol)) is not None and smin > 0:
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
                    vmax = await (ensure(symbol, notional=notional) if notional is not None else ensure(symbol))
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
    if callable(max_notl := getattr(ctx.leverage, "max_notional_for_leverage", None)):
        if (cap := max_notl(symbol, occupied_lev)) is not None:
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
            vmax_adj = (
                eff_n_lev
                if is_iso and n_vmax is not None and n_vmax < eff_n_lev
                else n_vmax
            )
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
    if mpos.entry_price > 0 and exp > 0 and _re.deviation_exceeded(mpos.entry_price, exp, ctx.policy):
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
        log.debug("deposit_share entry skip %s %s: reason=%s", ctx.account_id, key.symbol, dec.reason)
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


def _compute_isolated_margin_target(
    ctx: TargetBuildContext,
    mpos: dm.PositionState,
    fpos: dm.PositionState,
    current_abs: Decimal,
    actual_coll: Decimal,
    filters: dm.SymbolFilters,
) -> Decimal | None:
    share = _tg.resolve_deposit_share(ctx.master, mpos)
    if share is None or share <= 0:
        return None
    clamped = min(share, Decimal(1))
    f_base = (
        current_abs * fpos.entry_price / Decimal(max(1, fpos.leverage))
        if fpos.entry_price > 0
        else actual_coll
    )
    share_tgt = _tg.follower_equity_usdt(ctx.actual) * clamped
    l_coll = dm.isolated_collateral(mpos)
    l_base = (
        abs(mpos.qty) * mpos.entry_price / Decimal(mpos.leverage)
        if mpos.entry_price > 0 and mpos.leverage > 0
        else None
    )
    offset = _ZERO
    if mpos.entry_price > 0 and fpos.entry_price > 0:
        sign = Decimal(-1) if _tg.is_short_leg(mpos) else Decimal(1)
        offset = max(_ZERO, sign * current_abs * (fpos.entry_price - mpos.entry_price))
    if l_coll is not None and l_coll > 0 and l_base is not None and l_base > 0:
        if fpos.leverage >= mpos.leverage and abs(mpos.qty) > 0:
            desired = (current_abs * l_coll) / abs(mpos.qty) + offset
        else:
            ftgt = f_base * max(Decimal(1), l_coll / l_base) + offset
            if ftgt > actual_coll:
                desired = max(actual_coll, min(ftgt, share_tgt + offset))
            elif ftgt < actual_coll:
                desired = ftgt
            else:
                desired = actual_coll
    else:
        desired = share_tgt + offset
        meq = ctx.master.equity_usdt
        implied = meq * clamped if meq is not None and meq > 0 else None
        if (
            implied is not None
            and l_base is not None
            and l_base > 0
            and abs(implied - l_base) <= max(Decimal("0.05"), l_base * Decimal("0.01"))
        ):
            desired = f_base + offset
        elif offset == 0:
            slack = filters.step_size * max(fpos.entry_price, fpos.mark_price) / Decimal(max(1, fpos.leverage))
            if abs(actual_coll - f_base) <= Decimal("0.02") and _ZERO < desired - actual_coll <= slack:
                desired = actual_coll

    raw_delta = desired - actual_coll
    min_d = effective_margin_sync_min_delta(ctx.margin_sync_min_delta_usdt, actual_coll)
    if raw_delta > 0 and ctx.entries_allowed and ctx.master.stream_is_live:
        addable = _re.floor_to_step(min(raw_delta, _budget(ctx)), Decimal("0.01"))
        if addable >= min_d:
            _spend_budget(ctx, addable)
            return actual_coll + addable
    elif raw_delta < 0:
        base_px = max(fpos.entry_price, fpos.mark_price)
        notl = current_abs * base_px if base_px > 0 else _ZERO
        init_m = notl / Decimal(max(1, fpos.leverage)) if base_px > 0 else actual_coll
        cushion = _tg.isolated_margin_reduce_cushion(init_m, notl, ctx.fee_buffer)
        safe_floor = init_m + max(_ZERO, -fpos.unrealized_profit) + cushion
        reducible = _re.floor_to_step(max(_ZERO, actual_coll - max(desired, safe_floor)), Decimal("0.01"))
        if reducible >= min_d:
            return actual_coll - reducible
    return None


async def compute_existing_leg_deposit_share(
    ctx: TargetBuildContext,
    key: dm.PositionKey,
    mpos: dm.PositionState,
    fpos: dm.PositionState,
    master_mode: str | None,
    follower_mode: str | None,
    *,
    eff_stop: Decimal | None,
    filters: dm.SymbolFilters,
    venue_mark: Decimal | None,
) -> tuple[dm.TargetPosition, list[SkipRecord]]:
    skips: list[SkipRecord] = []
    mstop, mtp = _tg.quantized_master_protections(mpos, filters)
    mst = mpos.stop.type if mpos.stop else "STOP_MARKET"
    mtt = mpos.take_profit.type if mpos.take_profit else "TAKE_PROFIT_MARKET"
    cur_abs = abs(fpos.qty)
    if eff_stop is None and cur_abs > 0 and not ctx.allow_naked_positions:
        return _tg.flat_target(key, fpos.leverage, zero_reason=_ZR.SAFETY_NAKED), skips

    prev_abs, m_abs = await ctx.prev_master_abs(ctx.account_id, key), abs(mpos.qty)
    grow_req = prev_abs is not None and m_abs > prev_abs
    grow_sup, target_abs, lev = False, cur_abs, fpos.leverage
    target_iso: Decimal | None = None
    zr: dm.ZeroReason | None = None
    dust = False
    actual_coll = dm.isolated_collateral(fpos)

    if grow_req and not ctx.margin_sync_only:
        if not ctx.master_fresh or not ctx.master.stream_is_live or not ctx.entries_allowed:
            grow_sup = True
        elif master_mode is None or follower_mode != master_mode:
            sr = _SR.MARGIN_TYPE_UNKNOWN if master_mode is None else _SR.MARGIN_TYPE_MISMATCH
            skips.append(await ctx.skip_record(key, sr))
            grow_sup = True
        else:
            share = _tg.resolve_deposit_share(ctx.master, mpos)
            actual_lev, vmax = await resolve_deposit_share_leverage(ctx, key.symbol, mpos)
            if actual_lev is None:
                skips.append(await ctx.skip_record(key, _SR.LEVERAGE_NOT_READY))
                grow_sup = True
            elif share is None:
                grow_sup = True
            else:
                actual_lev = effective_deposit_share_symbol_leverage(
                    ctx, key, actual_lev, master_margin_type=master_mode
                )
                ref_px = (
                    mpos.mark_price
                    if mpos.mark_price > 0
                    else (fpos.mark_price if fpos.mark_price > 0 else fpos.entry_price)
                )
                ex_coll = (
                    actual_coll
                    if fpos.margin_type == "ISOLATED" and actual_coll is not None and actual_coll > 0
                    else cur_abs * max(fpos.entry_price, ref_px) / Decimal(max(1, fpos.leverage))
                )
                budget = _budget(ctx)
                desired_lev = mpos.leverage if mpos.leverage > 0 else ctx.policy.max_leverage
                l_coll, meq = dm.isolated_collateral(mpos), ctx.master.equity_usdt

                def _size_scale(lv: int, vm: int | None) -> tuple[dm.QtyDecision, Decimal]:
                    req_u = _tg.parity_margin_per_unit(
                        mpos,
                        expected_price=ref_px,
                        actual_leverage=lv,
                        desired_leverage=desired_lev,
                        master_margin_type=master_mode,
                    )
                    if l_coll and l_coll > 0 and meq and meq > 0 and desired_lev > 0 and m_abs > 0:
                        slev = min(lv, desired_lev)
                        dtot = _re.floor_to_step(
                            (m_abs * _tg.follower_equity_usdt(ctx.actual) * Decimal(slev))
                            / (meq * Decimal(desired_lev)),
                            filters.step_size,
                        )
                        w_d = _re.floor_to_step(max(_ZERO, dtot - cur_abs), filters.step_size)
                        max_a = (
                            _re.floor_to_step(max(_ZERO, budget) / req_u, filters.step_size)
                            if req_u > 0
                            else _ZERO
                        )
                        dq = min(w_d, max_a)
                        if filters.market_max_qty > 0:
                            dq = min(
                                dq,
                                _re.floor_to_step(max(_ZERO, filters.market_max_qty - cur_abs), filters.step_size),
                            )
                        if dq < filters.min_qty:
                            r = _SR.INSUFFICIENT_MARGIN if w_d >= filters.min_qty and max_a < w_d else _SR.BELOW_MIN_QTY
                            return dm.QtyDecision(None, r), req_u
                        if ref_px > 0 and dq * ref_px < filters.min_notional:
                            r = _SR.INSUFFICIENT_MARGIN if max_a < w_d else _SR.BELOW_MIN_NOTIONAL
                            return dm.QtyDecision(None, r), req_u
                        return dm.QtyDecision(dq, None), req_u
                    eff_vm = min(vm, lv) if vm is not None else lv
                    d = _re.deposit_share_scale_in_delta(
                        _tg.follower_equity_usdt(ctx.actual),
                        budget,
                        min(share, Decimal(1)),
                        ref_px,
                        desired_lev,
                        filters,
                        current_qty_abs=cur_abs,
                        existing_collateral_usdt=ex_coll,
                        venue_max_leverage=eff_vm,
                        operator_max_leverage=ctx.operator_max_leverage,
                        margin_cap=Decimal(1),
                    )
                    return d, req_u

                dec, actual_lev, req_u = await _refine_for_notional_bracket(
                    ctx,
                    key,
                    mpos,
                    master_mode,
                    actual_lev=actual_lev,
                    venue_max=vmax,
                    price=ref_px,
                    filters=filters,
                    size_fn=_size_scale,
                )
                if dec.qty is not None:
                    target_abs, lev = cur_abs + dec.qty, actual_lev
                    _spend_budget(ctx, dec.qty * req_u)
                else:
                    grow_sup = True
                    if dec.reason == _SR.INSUFFICIENT_MARGIN:
                        skips.append(await ctx.skip_record(key, _SR.INSUFFICIENT_MARGIN))
    elif not ctx.margin_sync_only and prev_abs is not None and m_abs < prev_abs:
        target_abs = _re.scaled_reduce(cur_abs, prev_abs, m_abs, filters)
        if target_abs == 0 and cur_abs > 0:
            zr, dust = _ZR.PROPORTIONAL_REDUCTION_DUST, True
    elif (
        fpos.margin_type == "ISOLATED"
        and master_mode == "ISOLATED"
        and actual_coll is not None
        and ctx.master_fresh
    ):
        target_iso = _compute_isolated_margin_target(ctx, mpos, fpos, cur_abs, actual_coll, filters)

    t_stop, tst = _tg.target_stop_for_existing(
        mpos, mstop, mst, fpos, allow_naked=ctx.allow_naked_positions, venue_mark_price=venue_mark
    )
    qty = -target_abs if _tg.is_short_leg(mpos) else target_abs
    return dm.TargetPosition(
        key,
        qty,
        t_stop,
        mtp,
        lev,
        tst,
        mtt,
        dust,
        zr,
        master_mode,
        grow_sup,
        target_isolated_margin=target_iso,
        allow_naked=ctx.allow_naked_positions,
    ), skips
