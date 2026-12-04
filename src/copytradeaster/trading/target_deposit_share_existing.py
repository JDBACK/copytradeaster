"""Deposit Share 1:1 existing-leg scale-in, proportional reduce, and isolated-margin sync."""

from __future__ import annotations

from decimal import Decimal
from typing import TYPE_CHECKING

from copytradeaster.domain import models as dm
from copytradeaster.risk import engine as _re
from copytradeaster.trading import target_deposit_share as _tds
from copytradeaster.trading import target_guards as _tg
from copytradeaster.trading.planner import effective_margin_sync_min_delta

if TYPE_CHECKING:
    from copytradeaster.trading.target_builder import SkipRecord, TargetBuildContext

_SR, _ZR, _ZERO = dm.SkipReason, dm.ZeroReason, Decimal(0)


def compute_isolated_margin_target(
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
            slack = (
                filters.step_size
                * max(fpos.entry_price, fpos.mark_price)
                / Decimal(max(1, fpos.leverage))
            )
            if (
                abs(actual_coll - f_base) <= Decimal("0.02")
                and _ZERO < desired - actual_coll <= slack
            ):
                desired = actual_coll

    raw_delta = desired - actual_coll
    min_d = effective_margin_sync_min_delta(ctx.margin_sync_min_delta_usdt, actual_coll)
    if raw_delta > 0 and ctx.entries_allowed and ctx.master.stream_is_live:
        addable = _re.floor_to_step(min(raw_delta, _tds._budget(ctx)), Decimal("0.01"))
        if addable >= min_d:
            _tds._spend_budget(ctx, addable)
            return actual_coll + addable
    elif raw_delta < 0:
        base_px = max(fpos.entry_price, fpos.mark_price)
        notl = current_abs * base_px if base_px > 0 else _ZERO
        init_m = notl / Decimal(max(1, fpos.leverage)) if base_px > 0 else actual_coll
        cushion = _tg.isolated_margin_reduce_cushion(init_m, notl, ctx.fee_buffer)
        safe_floor = init_m + max(_ZERO, -fpos.unrealized_profit) + cushion
        reducible = _re.floor_to_step(
            max(_ZERO, actual_coll - max(desired, safe_floor)), Decimal("0.01")
        )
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
            actual_lev, vmax = await _tds.resolve_deposit_share_leverage(ctx, key.symbol, mpos)
            if actual_lev is None:
                skips.append(await ctx.skip_record(key, _SR.LEVERAGE_NOT_READY))
                grow_sup = True
            elif share is None:
                grow_sup = True
            else:
                actual_lev = _tds.effective_deposit_share_symbol_leverage(
                    ctx, key, actual_lev, master_margin_type=master_mode
                )
                ref_px = (
                    mpos.mark_price
                    if mpos.mark_price > 0
                    else (fpos.mark_price if fpos.mark_price > 0 else fpos.entry_price)
                )
                ex_coll = (
                    actual_coll
                    if fpos.margin_type == "ISOLATED"
                    and actual_coll is not None
                    and actual_coll > 0
                    else cur_abs * max(fpos.entry_price, ref_px) / Decimal(max(1, fpos.leverage))
                )
                budget = _tds._budget(ctx)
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
                                _re.floor_to_step(
                                    max(_ZERO, filters.market_max_qty - cur_abs), filters.step_size
                                ),
                            )
                        if dq < filters.min_qty:
                            r = (
                                _SR.INSUFFICIENT_MARGIN
                                if w_d >= filters.min_qty and max_a < w_d
                                else _SR.BELOW_MIN_QTY
                            )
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

                dec, actual_lev, req_u = await _tds._refine_for_notional_bracket(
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
                    _tds._spend_budget(ctx, dec.qty * req_u)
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
        target_iso = compute_isolated_margin_target(ctx, mpos, fpos, cur_abs, actual_coll, filters)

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
