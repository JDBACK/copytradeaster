"""Per-follower desired target-state calculation pipeline."""

from __future__ import annotations

from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from decimal import Decimal
from functools import partial
from typing import TYPE_CHECKING, Any

from copytradeaster.aster.trading_api import AsterClient
from copytradeaster.domain import models as dm
from copytradeaster.logging_utils import get_logger
from copytradeaster.master.projector import MasterState
from copytradeaster.risk import engine as _re
from copytradeaster.storage.repositories import SyncBasisRepo
from copytradeaster.trading import external_close as _ec
from copytradeaster.trading import target_guards as _tg
from copytradeaster.trading.leverage import LeverageManager

if TYPE_CHECKING:
    from copytradeaster.trading.coordinator import Coordinator

log = get_logger(__name__)
_SR, _ZR = dm.SkipReason, dm.ZeroReason
LIQUIDATION_MMR_CUSHION, apply_operator_cap = _tg.LIQUIDATION_MMR_CUSHION, _tg.apply_operator_cap
authoritative_master_modes, effective_stop = _tg.authoritative_master_modes, _tg.effective_stop
entry_leverage_for_stop, filters_for = _tg.entry_leverage_for_stop, _tg.filters_for
liquidation_violated, stop_usable = _tg.liquidation_violated, _tg.stop_usable
target_stop_for_existing = _tg.target_stop_for_existing


@dataclass(slots=True)
class SkipRecord:
    symbol: str
    reason: dm.SkipReason
    pos_side: dm.PosSide = dm.PosSide.BOTH
    trade_id: int | None = None


@dataclass(slots=True)
class TargetBuildContext:
    account_id: str
    master: MasterState
    actual: dm.AccountState
    policy: dm.RiskPolicy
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
    skip_record: Callable[[dm.PositionKey, dm.SkipReason], Awaitable[SkipRecord]]
    external_close_block_reason: Callable[[str, dm.PositionKey], Awaitable[str | None]]
    own_protective_filled: Callable[[str, dm.PositionKey], Awaitable[bool]]
    ended_by_own_protective: Callable[[str, dm.PositionKey], Awaitable[bool]]
    prev_master_abs: Callable[[str, dm.PositionKey], Awaitable[Decimal | None]]


async def build_targets_for_coordinator(
    coord: Coordinator,
    account_id: str,
    master: MasterState,
    actual: dm.AccountState,
    policy: dm.RiskPolicy,
    *,
    client: AsterClient | None = None,
    master_fresh: bool | None = None,
    active_trade_cache: dict[dm.PositionKey, int | None] | None = None,
) -> tuple[list[dm.TargetPosition], list[SkipRecord]]:
    async def _prev(aid: str, key: dm.PositionKey) -> Decimal | None:
        row = await coord._basis.get(aid, key.symbol, key.pos_side.value) if coord._basis else None
        return val if row and (val := Decimal(str(row["master_ref_abs"]))) > 0 else None

    c = coord
    kw = dict(basis=c._basis, trades=c._trades, active_trade_cache=active_trade_cache)
    fresh = c._state_fresh(master) if master_fresh is None else master_fresh
    allowed = await c._entries_allowed(policy)
    ext = partial(_ec.external_close_block_reason, **kw)
    own = partial(_ec.own_protective_filled, **kw)
    end = partial(_ec.ended_by_own_protective, links=c._links, client_lookup=c._client_for, **kw)
    leg = (account_id, master, actual, policy, client)
    cfg = (fresh, allowed, c._whitelist, c._filters_provider(), c._fee_buffer)
    risk = (c._leverage, c._operator_max_leverage, c._liquidation_buffer_pct)
    tail = (c._max_total_risk_pct, c._basis, c._skip_record, ext, own, end, _prev)
    return await build_targets(TargetBuildContext(*leg, *cfg, *risk, *tail))


def _master_prot(mpos: dm.PositionState) -> tuple[Decimal | None, Decimal | None, str, str]:
    ms, mtp = mpos.stop, mpos.take_profit
    return (
        ms.stop_price if ms else None,
        mtp.stop_price if mtp else None,
        ms.type if ms else "STOP_MARKET",
        mtp.type if mtp else "TAKE_PROFIT_MARKET",
    )


async def _resolve_legacy_leverage(
    ctx: TargetBuildContext, sym: str, mpos: dm.PositionState
) -> int:
    if ctx.client is not None and callable(resolver := getattr(ctx.client, "max_leverage", None)):
        res = await resolver(ctx.account_id, sym)
        if type(res) is not int or res <= 0:
            raise ValueError("invalid exchange maximum leverage")
    elif isinstance(ctx.client, AsterClient):
        raise RuntimeError("AsterClient maximum leverage operation is unavailable")
    else:
        pmax = ctx.policy.max_leverage
        res = min(mpos.leverage, pmax) if mpos.leverage > 0 else pmax
    capped = apply_operator_cap(res, ctx.operator_max_leverage)
    assert capped is not None
    return capped


def _lev_for_stop(
    ctx: TargetBuildContext, entry: Decimal, stop: Decimal, lev: int | None, mode: str | None
) -> int | None:
    return entry_leverage_for_stop(
        entry,
        stop,
        ctx.policy,
        lev,
        liquidation_buffer_pct=ctx.liquidation_buffer_pct,
        operator_max_leverage=ctx.operator_max_leverage,
        fee_buffer=ctx.fee_buffer,
        margin_type=mode,
    )


async def _check_episode_latches(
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


async def _compute_fresh_entry_target(
    ctx: TargetBuildContext,
    key: dm.PositionKey,
    mpos: dm.PositionState,
    fpos: dm.PositionState | None,
    master_mode: str | None,
    follower_mode: str | None,
) -> tuple[dm.TargetPosition | None, SkipRecord | None]:
    aid, sym, ps = ctx.account_id, key.symbol, key.pos_side.value
    if master_mode is None:
        return None, await ctx.skip_record(key, _SR.MARGIN_TYPE_UNKNOWN)
    occ = any(p.qty != 0 and p.key.symbol == sym for p in ctx.actual.positions.values())
    if follower_mode != master_mode and occ:
        prot = fpos and (fpos.stop or fpos.take_profit or fpos.extra_stops or fpos.extra_tps)
        t = _tg.flat_target(key, fpos.leverage, margin_type=master_mode) if prot else None
        return t, await ctx.skip_record(key, _SR.MARGIN_TYPE_MISMATCH)

    mstop, mtp, mst, mtt = _master_prot(mpos)
    if not stop_usable(mpos, mstop):
        return None, await ctx.skip_record(key, _SR.NO_STOP)
    assert mstop is not None
    exp = mpos.mark_price if mpos.mark_price > 0 else mpos.entry_price
    skip: dm.SkipReason | None = None
    if (
        mpos.entry_price > 0
        and exp > 0
        and _re.deviation_exceeded(mpos.entry_price, exp, ctx.policy)
    ):
        skip = _SR.ENTRY_DEVIATION
    elif not ctx.master_fresh:
        skip = _SR.STALE_MASTER
    elif await ctx.ended_by_own_protective(aid, key):
        skip = _SR.OWN_PROTECTIVE_FILLED
    elif ctx.basis and await ctx.basis.is_zero_target(aid, sym, ps):
        skip = _SR.INTENTIONAL_FLAT
    elif not ctx.entries_allowed:
        skip = _SR.PAUSED
    if skip is not None:
        return None, await ctx.skip_record(key, skip)

    if ctx.leverage is not None:
        if not ctx.leverage.is_ready(aid, sym):
            ctx.leverage.request_prepare(aid, sym)
            return None, await ctx.skip_record(key, _SR.LEVERAGE_NOT_READY)
        lev = apply_operator_cap(ctx.leverage.confirmed(aid, sym), ctx.operator_max_leverage)
    else:
        lev = await _resolve_legacy_leverage(ctx, sym, mpos)

    if master_mode == "ISOLATED" and _tg.isolated_margin_shortfall((exp,), mstop, ctx.fee_buffer):
        return None, await ctx.skip_record(key, _SR.INSUFFICIENT_MARGIN)

    lev = _lev_for_stop(ctx, exp, mstop, lev, master_mode)
    flt = filters_for(ctx.filters_by_symbol, sym)
    dec = _re.entry_quantity(
        ctx.policy, ctx.actual.available_usdt, exp, mstop, flt, ctx.fee_buffer, leverage=lev
    )
    if dec.reason is not None:
        log.debug("entry skip %s %s: reason=%s", aid, sym, dec.reason)
        return None, await ctx.skip_record(key, dec.reason)
    qty = dec.qty if mpos.qty > 0 else -dec.qty
    return dm.TargetPosition(
        key, qty, mstop, mtp, lev or 0, mst, mtt, margin_type=master_mode
    ), None


async def _compute_existing_leg_target(
    ctx: TargetBuildContext,
    key: dm.PositionKey,
    mpos: dm.PositionState,
    fpos: dm.PositionState,
    master_mode: str | None,
    follower_mode: str | None,
) -> tuple[dm.TargetPosition, list[SkipRecord]]:
    aid, sym, skips = ctx.account_id, key.symbol, []
    m_qty, cur_abs = mpos.qty, abs(fpos.qty)
    mstop, mtp, mst, mtt = _master_prot(mpos)
    eff_stop, _ = effective_stop(mpos, mstop, fpos)
    flt = filters_for(ctx.filters_by_symbol, sym)
    eff_z = Decimal(0) if eff_stop is None else eff_stop
    cap = _re.post_fill_cap(
        ctx.policy, ctx.actual.available_usdt, fpos.entry_price, eff_z, flt, ctx.fee_buffer
    )
    liq = eff_stop is not None and liquidation_violated(fpos, eff_stop, ctx.liquidation_buffer_pct)
    flat_zr = _ZR.FLIP_CLOSE if fpos.qty * m_qty <= 0 else None
    if flat_zr is None and eff_stop is None and cur_abs > 0:
        flat_zr = _ZR.SAFETY_NAKED
    elif flat_zr is None and liq:
        flat_zr = _ZR.LIQUIDATION_VIOLATION
    if flat_zr is not None:
        return _tg.flat_target(key, fpos.leverage, zero_reason=flat_zr), skips

    prev_abs, m_abs = await ctx.prev_master_abs(aid, key), abs(m_qty)
    from_reduce = stop_move = grow_sup = False
    grow_req = prev_abs is not None and m_abs > prev_abs
    if grow_req:
        target_abs, grow_sup = (cap, False) if ctx.master_fresh else (cur_abs, cap > cur_abs)
    elif prev_abs is not None and m_abs < prev_abs:
        from_reduce, target_abs = True, _re.scaled_reduce(cur_abs, prev_abs, m_abs, flt)
    elif mstop != (fpos.stop.stop_price if fpos.stop else None):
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

    t_stop, tst = target_stop_for_existing(mpos, mstop, mst, fpos)
    lev: int | None = fpos.leverage
    if target_abs > cur_abs:
        if ctx.leverage is not None:
            if (conf := ctx.leverage.confirmed(aid, sym)) is not None:
                lev = apply_operator_cap(conf, ctx.operator_max_leverage) or conf
        else:
            lev = await _resolve_legacy_leverage(ctx, sym, mpos)
        if master_mode == "ISOLATED":
            exp = fpos.mark_price or mpos.mark_price or fpos.entry_price
            if _tg.isolated_margin_shortfall((exp, fpos.entry_price), t_stop, ctx.fee_buffer):
                target_abs, grow_sup = cur_abs, grow_sup or grow_req
                skips.append(await ctx.skip_record(key, _SR.INSUFFICIENT_MARGIN))
            else:
                assert t_stop is not None
                l1 = _lev_for_stop(ctx, exp, t_stop, lev, master_mode)
                l2 = _lev_for_stop(ctx, fpos.entry_price, t_stop, lev, master_mode)
                if l1 is not None and l2 is not None:
                    lev = min(l1, l2)

    qty = target_abs if m_qty > 0 else -target_abs
    t = dm.TargetPosition(
        key, qty, t_stop, mtp, lev or 0, tst, mtt, dust, zr, master_mode, grow_sup
    )
    return t, skips


async def build_targets(
    ctx: TargetBuildContext,
) -> tuple[list[dm.TargetPosition], list[SkipRecord]]:
    """Build per-symbol desired targets and skip records for one follower."""
    targets = [
        _tg.flat_target(k, pos.leverage, zero_reason=_ZR.MASTER_CLOSED)
        for k, pos in ctx.actual.positions.items()
        if k.symbol in ctx.whitelist
        and ((mp := ctx.master.positions.get(k)) is None or mp.qty == 0)
    ]
    skips: list[SkipRecord] = []
    modes = authoritative_master_modes(ctx.master, ctx.whitelist)
    for key, mpos in ctx.master.positions.items():
        if key.symbol not in ctx.whitelist or mpos.qty == 0:
            continue
        fpos = ctx.actual.positions.get(key)
        if (latched := await _check_episode_latches(ctx, key, fpos)) is not None:
            targets.append(latched[0])
            skips.append(latched[1])
            continue
        mm, fm = modes.get(key.symbol), ctx.actual.symbol_margin_types.get(key.symbol)
        if fpos is None or fpos.qty == 0:
            t, sk = await _compute_fresh_entry_target(ctx, key, mpos, fpos, mm, fm)
            targets.extend([t] if t is not None else ())
            skips.extend([sk] if sk is not None else ())
        else:
            t, sk_list = await _compute_existing_leg_target(ctx, key, mpos, fpos, mm, fm)
            targets.append(t)
            skips.extend(sk_list)

    if (mr := ctx.max_total_risk_pct) is not None:
        from copytradeaster.risk.account_budget import reserve_account_budget

        mpos_map, flts, fb = ctx.master.positions, ctx.filters_by_symbol, ctx.fee_buffer
        targets = reserve_account_budget(
            ctx.actual, targets, mpos_map, flts, max_total_risk_pct=mr, fee_buffer_pct=fb
        )
    return targets, skips
