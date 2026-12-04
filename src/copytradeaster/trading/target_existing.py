"""Existing-leg target calculation for stop_risk and deposit_share modes."""

from __future__ import annotations

from decimal import Decimal
from typing import TYPE_CHECKING

from copytradeaster.domain import models as dm
from copytradeaster.risk import engine as _re
from copytradeaster.trading import target_deposit_share_existing as _tdse
from copytradeaster.trading import target_guards as _tg

if TYPE_CHECKING:
    from copytradeaster.trading.target_builder import SkipRecord, TargetBuildContext

_SR, _ZR = dm.SkipReason, dm.ZeroReason


async def compute_existing_leg_target(
    ctx: TargetBuildContext,
    key: dm.PositionKey,
    mpos: dm.PositionState,
    fpos: dm.PositionState,
    master_mode: str | None,
    follower_mode: str | None,
    *,
    venue_mark: Decimal | None,
    resolve_legacy_leverage,
    lev_for_stop,
) -> tuple[dm.TargetPosition, list[SkipRecord]]:
    aid, sym, skips = ctx.account_id, key.symbol, []
    m_qty, cur_abs = mpos.qty, abs(fpos.qty)
    flt = _tg.filters_for(ctx.filters_by_symbol, sym)
    mstop, mtp = _tg.quantized_master_protections(mpos, flt)
    mst = mpos.stop.type if mpos.stop else "STOP_MARKET"
    mtt = mpos.take_profit.type if mpos.take_profit else "TAKE_PROFIT_MARKET"
    eff_stop, _ = _tg.effective_stop(mpos, mstop, fpos, venue_mark_price=venue_mark)
    eff_z = Decimal(0) if eff_stop is None else eff_stop
    cap = _re.post_fill_cap(
        ctx.policy, ctx.actual.available_usdt, fpos.entry_price, eff_z, flt, ctx.fee_buffer
    )
    if key.pos_side == dm.PosSide.BOTH and fpos.qty * m_qty <= 0:
        return _tg.flat_target(key, fpos.leverage, zero_reason=_ZR.FLIP_CLOSE), skips
    if ctx.sizing_mode == "deposit_share":
        return await _tdse.compute_existing_leg_deposit_share(
            ctx,
            key,
            mpos,
            fpos,
            master_mode,
            follower_mode,
            eff_stop=eff_stop,
            filters=flt,
            venue_mark=venue_mark,
        )
    liq = eff_stop is not None and _tg.liquidation_violated(
        fpos, eff_stop, ctx.liquidation_buffer_pct
    )
    flat_zr = (
        _ZR.SAFETY_NAKED
        if (eff_stop is None and cur_abs > 0 and not ctx.allow_naked_positions)
        else (_ZR.LIQUIDATION_VIOLATION if liq else None)
    )
    if flat_zr is not None:
        return _tg.flat_target(key, fpos.leverage, zero_reason=flat_zr), skips

    prev_abs, m_abs = await ctx.prev_master_abs(aid, key), abs(m_qty)
    from_reduce = stop_move = grow_sup = False
    grow_req = prev_abs is not None and m_abs > prev_abs
    if grow_req:
        if eff_stop is None:
            target_abs, grow_sup = cur_abs, True
        else:
            target_abs, grow_sup = (cap, False) if ctx.master_fresh else (cur_abs, cap > cur_abs)
    elif prev_abs is not None and m_abs < prev_abs:
        from_reduce, target_abs = True, _re.scaled_reduce(cur_abs, prev_abs, m_abs, flt)
    elif mstop != (fpos.stop.stop_price if fpos.stop else None):
        if eff_stop is None and ctx.allow_naked_positions:
            target_abs = cur_abs
        else:
            stop_move, target_abs = True, min(cur_abs, max(cap, Decimal(0)))
    else:
        from_reduce, target_abs = True, _re.scaled_reduce(cur_abs, prev_abs or m_abs, m_abs, flt)

    if target_abs > cur_abs:
        blocked = not ctx.entries_allowed
        if not blocked and (master_mode is None or follower_mode != master_mode):
            sr = _SR.MARGIN_TYPE_UNKNOWN if master_mode is None else _SR.MARGIN_TYPE_MISMATCH
            skips.append(await ctx.skip_record(key, sr))
            blocked = True
        elif not blocked and ctx.leverage and not ctx.leverage.is_ready(aid, sym):
            ctx.leverage.request_prepare(aid, sym)
            blocked = True
        if blocked:
            target_abs, grow_sup = cur_abs, grow_sup or grow_req

    pre_dust = target_abs == 0 and cur_abs > 0 and from_reduce
    if eff_stop is not None and cap < cur_abs and ctx.master_fresh:
        target_abs = min(target_abs, cap)
    zero_now = target_abs == 0 and cur_abs > 0
    alt = _ZR.STOP_MOVE if stop_move else _ZR.RISK_CAP
    zr = (_ZR.PROPORTIONAL_REDUCTION_DUST if pre_dust else alt) if zero_now else None
    dust = zero_now and pre_dust

    t_stop, tst = _tg.target_stop_for_existing(
        mpos, mstop, mst, fpos, allow_naked=ctx.allow_naked_positions, venue_mark_price=venue_mark
    )
    lev: int | None = fpos.leverage
    if target_abs > cur_abs:
        if ctx.leverage is not None:
            if (conf := ctx.leverage.confirmed(aid, sym)) is not None:
                lev = _tg.apply_operator_cap(conf, ctx.operator_max_leverage) or conf
        else:
            lev = await resolve_legacy_leverage(ctx, sym, mpos)
        if master_mode == "ISOLATED":
            exp = fpos.mark_price or mpos.mark_price or fpos.entry_price
            if _tg.isolated_margin_shortfall((exp, fpos.entry_price), t_stop, ctx.fee_buffer):
                target_abs, grow_sup = cur_abs, grow_sup or grow_req
                skips.append(await ctx.skip_record(key, _SR.INSUFFICIENT_MARGIN))
            else:
                assert t_stop is not None
                l1 = lev_for_stop(ctx, exp, t_stop, lev, master_mode)
                l2 = lev_for_stop(ctx, fpos.entry_price, t_stop, lev, master_mode)
                if l1 is not None and l2 is not None:
                    lev = min(l1, l2)

    qty = target_abs if m_qty > 0 else -target_abs
    t = dm.TargetPosition(
        key,
        qty,
        t_stop,
        mtp,
        lev or 0,
        tst,
        mtt,
        dust,
        zr,
        master_mode,
        grow_sup,
        allow_naked=ctx.allow_naked_positions,
    )
    return t, skips


def venue_mark_price(
    ctx: TargetBuildContext, key: dm.PositionKey, fpos: dm.PositionState | None
) -> Decimal | None:
    if fpos is not None and fpos.mark_price > 0:
        return fpos.mark_price
    mark = ctx.actual.symbol_mark_prices.get(key.symbol)
    return mark if mark is not None and mark > 0 else None


async def resolve_legacy_leverage(ctx: TargetBuildContext, sym: str, mpos: dm.PositionState) -> int:
    from copytradeaster.aster.trading_api import AsterClient

    if ctx.client is not None and callable(resolver := getattr(ctx.client, "max_leverage", None)):
        res = await resolver(ctx.account_id, sym)
        if type(res) is not int or res <= 0:
            raise ValueError("invalid exchange maximum leverage")
    elif isinstance(ctx.client, AsterClient):
        raise RuntimeError("AsterClient maximum leverage operation is unavailable")
    else:
        pmax = ctx.policy.max_leverage
        res = min(mpos.leverage, pmax) if mpos.leverage > 0 else pmax
    capped = _tg.apply_operator_cap(res, ctx.operator_max_leverage)
    assert capped is not None
    return capped


async def check_episode_latches(
    ctx: TargetBuildContext, key: dm.PositionKey, fpos: dm.PositionState | None
) -> tuple[dm.TargetPosition, SkipRecord] | None:
    lev = fpos.leverage if fpos is not None else ctx.actual.symbol_leverages.get(key.symbol, 0)
    if (block := await ctx.external_close_block_reason(ctx.account_id, key)) is not None:
        is_upg = block == "UPGRADE_FLAT_CAUSE_UNKNOWN"
        r = _SR.UPGRADE_FLAT_CAUSE_UNKNOWN if is_upg else _SR.EXTERNAL_FOLLOWER_CLOSE
        t = _tg.flat_target(key, lev, hold_flat=True, zero_reason=_ZR.EXTERNAL_FOLLOWER_CLOSE)
        return t, await ctx.skip_record(key, r)
    if ctx.basis is not None and await ctx.own_protective_filled(ctx.account_id, key):
        t = _tg.flat_target(key, lev, hold_flat=True, zero_reason=_ZR.OWN_PROTECTIVE_FILLED)
        return t, await ctx.skip_record(key, _SR.OWN_PROTECTIVE_FILLED)
    return None


def build_master_closed_targets(ctx: TargetBuildContext) -> list[dm.TargetPosition]:
    targets: list[dm.TargetPosition] = []
    for k, pos in ctx.actual.positions.items():
        if not _tg.symbol_allowed(
            k.symbol,
            ctx.whitelist,
            ctx.filters_by_symbol,
            allow_dynamic_symbols=ctx.allow_dynamic_symbols,
        ):
            continue
        if (mp := ctx.master.positions.get(k)) is None or mp.qty == 0:
            if ctx.master.is_scrolled:
                vis, open_eps = ctx.master.visible_keys, ctx.master.open_episode_keys
                if (open_eps is None or k in open_eps) and (vis is None or k not in vis):
                    continue
            targets.append(_tg.flat_target(k, pos.leverage, zero_reason=_ZR.MASTER_CLOSED))
    return targets
