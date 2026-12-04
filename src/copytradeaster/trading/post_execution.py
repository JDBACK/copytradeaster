"""Plan context binding, sizing-basis persistence, and post-execution safety convergence."""

from __future__ import annotations

import json
from contextlib import suppress
from dataclasses import replace as dc_replace
from decimal import Decimal
from typing import TYPE_CHECKING

from copytradeaster.domain import models as dm
from copytradeaster.logging_utils import safe_fragment
from copytradeaster.master.projector import MasterState
from copytradeaster.notifications.models import NotificationSeverity
from copytradeaster.storage import repositories as sr
from copytradeaster.trading import external_close as _ec
from copytradeaster.trading import target_guards as _tg
from copytradeaster.trading.executor import command_key_of
from copytradeaster.trading.planner import build_plan, quantize_price_to_tick

if TYPE_CHECKING:
    from copytradeaster.trading.coordinator import Coordinator, FollowerRuntime

type _Cache = dict[dm.PositionKey, int | None] | None
_AK, _ZR = dm.ActionKind, dm.ZeroReason
_PROT_KINDS = (_AK.PLACE_STOP, _AK.PLACE_TP, _AK.CANCEL_ORDER)
_HOLD_REASONS = (_ZR.EXTERNAL_FOLLOWER_CLOSE, _ZR.OWN_PROTECTIVE_FILLED)
_CANON_ATTRS = ("stop_type", "tp_type", "leverage", "margin_type", "hold_flat_until_episode_end")


def _leg(a: dm.ExecutionAction) -> tuple[str, str]:
    return (a.symbol, str(a.payload.get("positionSide", a.position_side.value)))


def _rkw(c: Coordinator, cache: _Cache) -> dict:
    return dict(basis=c._basis, trades=c._trades, commands=c.commands, active_trade_cache=cache)


def observe_closes(c: Coordinator, aid: str, m: MasterState, act: dm.AccountState, cache: _Cache):
    kw = dict(
        whitelist=c._whitelist,
        links=c._links,
        client_lookup=c._client_for,
        allow_dynamic_symbols=bool(getattr(c, "_allow_dynamic_symbols", False)),
        filters_by_symbol=c._filters_provider(),
        **_rkw(c, cache),
    )
    return _ec.observe_external_follower_closes(aid, m, act, **kw)


def bind_plan(
    c: Coordinator, aid: str, tgts: list, pl: dm.ExecutionPlan, act: dm.AccountState, cache: _Cache
):
    return bind_plan_context(aid, tgts, pl, act, **_rkw(c, cache))


def canonical_target(t: dm.TargetPosition) -> str:
    d = {k: getattr(t, k) for k in _CANON_ATTRS}
    d["qty"] = str(t.qty)
    d["stop_price"] = None if t.stop_price is None else str(t.stop_price)
    d["tp_price"] = None if t.tp_price is None else str(t.tp_price)
    d["zero_reason"] = None if t.zero_reason is None else t.zero_reason.value
    if t.target_isolated_margin is not None:
        d["target_isolated_margin"] = str(t.target_isolated_margin)
    if t.allow_naked:
        d["allow_naked"] = True
    return json.dumps(d, sort_keys=True, separators=(",", ":"))


def targets_at_actual_qty(
    targets: list[dm.TargetPosition], actual: dm.AccountState
) -> list[dm.TargetPosition]:
    return [
        dc_replace(t, qty=p.qty if (p := actual.positions.get(t.key)) is not None else Decimal(0))
        for t in targets
    ]


def _prot_drifted(a: dm.ExecutionAction, p: dm.PositionState | None) -> bool:
    cur = (p.stop if a.kind == _AK.PLACE_STOP else p.take_profit) if p else None
    return cur is None or cur.stop_price != Decimal(a.payload["stopPrice"])


def _cancel_drifted(
    a: dm.ExecutionAction, act: dm.AccountState, p: dm.PositionState | None
) -> bool:
    if (old := a.replaces_client_order_id or a.payload.get("origClientOrderId")) is None:
        return False
    in_pos = bool(p and any(x and x.client_order_id == old for x in (p.stop, p.take_profit)))
    return in_pos or any(
        isinstance(r, dict) and r.get("client_order_id", r.get("clientOrderId")) == old
        for r in act.open_orders
    )


def _adjust_margin_drifted(
    a: dm.ExecutionAction, p: dm.PositionState | None, t: dm.TargetPosition
) -> bool:
    coll = dm.isolated_collateral(p) if p is not None else None
    if coll is None or t.target_isolated_margin is None:
        return False
    wanted = Decimal(a.payload.get("amount", "0"))
    if wanted <= 0:
        return False
    return (
        t.target_isolated_margin - coll >= wanted
        if str(a.payload.get("type", "1")) == "1"
        else coll - t.target_isolated_margin >= wanted
    )


_DRIFT_CHECKS = {
    _AK.SET_MARGIN_TYPE: lambda a, s, _p, t: s.symbol_margin_types.get(a.symbol) != t.margin_type,
    _AK.SET_LEVERAGE: lambda _a, _s, p, t: p is None or p.leverage != t.leverage,
    _AK.ADJUST_MARGIN: lambda a, _s, p, t: _adjust_margin_drifted(a, p, t),
    _AK.MARKET_OPEN: lambda _a, _s, p, t: p is None or abs(p.qty) < abs(t.qty),
    _AK.MARKET_CLOSE: lambda _a, _s, p, t: p is not None and abs(p.qty) > abs(t.qty),
    _AK.PLACE_STOP: lambda a, _s, p, _t: _prot_drifted(a, p),
    _AK.PLACE_TP: lambda a, _s, p, _t: _prot_drifted(a, p),
    _AK.CANCEL_ORDER: lambda a, s, p, _t: _cancel_drifted(a, s, p),
}


def action_actual_drifted(
    action: dm.ExecutionAction, actual: dm.AccountState, target: dm.TargetPosition
) -> bool:
    """Return whether a previously confirmed action's effect is absent on the exchange."""
    fn = _DRIFT_CHECKS.get(action.kind)
    return fn(action, actual, actual.positions.get(target.key), target) if fn else False


async def _resolve_trade_id(
    trades: sr.CopyTradeRepo, sym: str, ps: str, cache: _Cache = None
) -> int | None:
    key = None
    with suppress(ValueError):
        key = dm.PositionKey(sym, dm.PosSide(ps))
    if cache is not None and key is not None and (cached := cache.get(key)) is not None:
        return cached
    if (row := await trades.active_trade(sym, ps)) is not None:
        tid = int(row["trade_id"])
        if cache is not None and key is not None:
            cache[key] = tid
        return tid
    row = await trades.latest_trade(sym, ps)
    return int(row["trade_id"]) if row is not None else None


async def bind_plan_context(
    account_id: str,
    targets: list[dm.TargetPosition],
    plan: dm.ExecutionPlan,
    actual: dm.AccountState,
    *,
    basis: sr.SyncBasisRepo | None,
    trades: sr.CopyTradeRepo,
    commands: sr.CommandRepo,
    active_trade_cache: _Cache = None,
) -> dm.ExecutionPlan:
    """Attach per-action trade attribution and idempotency revision to a plan."""
    by_leg: dict[tuple[str, str], list[dm.ExecutionAction]] = {}
    resolved: dict[tuple[str, str], int | None] = {}
    for a in plan.actions:
        if (leg := _leg(a)) not in resolved:
            resolved[leg] = await _resolve_trade_id(trades, *leg, active_trade_cache)
        by_leg.setdefault(leg, []).append(a)

    revs: dict[tuple[str, str], int] = {}
    for t in targets:
        leg = (t.key.symbol, t.key.pos_side.value)
        if not (acts := by_leg.get(leg)):
            continue
        canon = canonical_target(t)
        row = await basis.get(account_id, *leg) if basis else None
        if row is None or row["issued_target"] != canon:
            revs[leg] = await basis.bump_revision(account_id, *leg, canon) if basis else 0
            continue
        rev, tid = int(row["revision"]), resolved[leg]
        for a in acts:
            cand = dc_replace(a, trade_id=plan.trade_id if tid is None else tid, revision=rev)
            cmd = await commands.get(command_key_of(plan, cand))
            if cmd and str(cmd["status"]) == "CONFIRMED" and action_actual_drifted(a, actual, t):
                rev = await basis.bump_revision(account_id, *leg, canon) if basis else rev
                break
        revs[leg] = rev

    actions = [
        dc_replace(
            a,
            trade_id=plan.trade_id if (tid := resolved[_leg(a)]) is None else tid,
            revision=revs.get(_leg(a), 0),
        )
        for a in plan.actions
    ]
    return dc_replace(plan, actions=actions)


async def persist_refs(
    account_id: str,
    targets: list[dm.TargetPosition],
    *,
    failed: bool = False,
    failed_keys: set[dm.PositionKey] | None = None,
    master: MasterState,
    basis: sr.SyncBasisRepo | None,
) -> None:
    """Update persisted sizing basis per converged leg despite unrelated action failures."""
    if basis is None or (failed_keys is None and failed):
        return
    for t in targets:
        if failed_keys is not None and t.key in failed_keys:
            continue
        sym, ps, mpos = t.key.symbol, t.key.pos_side.value, master.positions.get(t.key)
        if t.qty == 0:
            hold = t.hold_flat_until_episode_end and mpos is not None and mpos.qty != 0
            if hold and t.zero_reason in _HOLD_REASONS:
                continue
            if hold and t.zero_reason is _ZR.PROPORTIONAL_REDUCTION_DUST:
                await basis.mark_zero_target(account_id, sym, ps)
            else:
                await basis.clear(account_id, sym, ps)
        elif mpos is not None:
            ref_abs, row = abs(mpos.qty), await basis.get(account_id, sym, ps)
            cur = Decimal(str(row["master_ref_abs"])) if row is not None else None
            if not (t.preserve_master_ref and cur is not None and cur > 0) and cur != ref_abs:
                await basis.upsert_ref(account_id, sym, ps, ref_abs)


def _has_full_working_stop(pos: dm.PositionState | None) -> bool:
    if pos is None or pos.qty == 0 or pos.stop is None:
        return False
    return pos.stop.close_position or pos.stop.orig_qty >= abs(pos.qty)


async def post_execution_converge(
    coord: Coordinator,
    fr: FollowerRuntime,
    master: MasterState,
    targets: list[dm.TargetPosition],
    executed_plan: dm.ExecutionPlan,
    executed_results: list,
    *,
    active_trade_cache: _Cache = None,
    flattened_reasons: dict[dm.PositionKey, dm.ZeroReason] | None = None,
    out_snapshot: list[dm.AccountState] | None = None,
) -> list:
    """Synchronously protect the post-fill remainder or flatten unsafe entries."""
    aid, client, flt = fr.account_id, fr.client, coord._filters_provider()
    coid, wt = coord._coid_factory, coord._working_type
    allow_naked = bool(getattr(coord, "_allow_naked_positions", False))
    allow_dyn = bool(getattr(coord, "_allow_dynamic_symbols", False))
    sizing_mode = str(getattr(coord, "_sizing_mode", "stop_risk"))

    def _plan(st: dm.AccountState, tgts: list[dm.TargetPosition]) -> dm.ExecutionPlan:
        return build_plan(st, dm.TargetState(aid, tgts), flt, coid(), working_type=wt)

    def _key(a: dm.ExecutionAction) -> dm.PositionKey:
        return dm.PositionKey(a.symbol, dm.PosSide(a.payload.get("positionSide", "BOTH")))

    actual = await coord._snapshot(fr)
    await observe_closes(coord, aid, master, actual, active_trade_cache)
    adjusted = targets_at_actual_qty(targets, actual)
    prot = _plan(actual, adjusted)
    p_acts = [
        dc_replace(a, depends_on_action_id=None) for a in prot.actions if a.kind in _PROT_KINDS
    ]
    prot = dc_replace(prot, actions=p_acts)
    results: list = []
    if prot.actions:
        bound = await bind_plan(coord, aid, adjusted, prot, actual, active_trade_cache)
        results.extend(await coord._executor.submit(bound, client=client))
        verified = await coord._snapshot(fr)
        await observe_closes(coord, aid, master, verified, active_trade_cache)
        ver = _plan(verified, targets_at_actual_qty(targets, verified))
    else:
        verified, ver = actual, prot
    if out_snapshot is not None:
        out_snapshot.append(verified)

    unres = {_key(a) for a in ver.actions if a.kind == _AK.PLACE_STOP}
    opened = {
        _key(a)
        for a, r in zip(executed_plan.actions, executed_results, strict=True)
        if a.kind == _AK.MARKET_OPEN and r.status == "CONFIRMED"
    }
    reasons = {
        k: _ZR.SAFETY_UNPROTECTED_ENTRY
        for k in (opened & unres)
        if not _has_full_working_stop(verified.positions.get(k))
    }
    by_key = {t.key: t for t in targets}
    for key, pos in verified.positions.items():
        mpos = master.positions.get(key)
        allowed = (
            _tg.symbol_allowed(key.symbol, coord._whitelist, flt, allow_dynamic_symbols=allow_dyn)
            if hasattr(_tg, "symbol_allowed")
            else (key.symbol in coord._whitelist)
        )
        if pos.qty == 0 or not allowed or mpos is None or mpos.qty == 0:
            continue
        des = by_key.get(key)
        leg_naked = allow_naked or (des is not None and des.allow_naked)
        if key in opened and des is not None and pos.margin_type != des.margin_type:
            reasons.setdefault(key, _ZR.MARGIN_MODE_VIOLATION)
            continue
        mstop = mpos.stop.stop_price if mpos.stop else None
        if mstop is not None and (sf := flt.get(key.symbol)) is not None:
            is_short = mpos.key.pos_side == dm.PosSide.SHORT or mpos.qty < 0
            mstop = quantize_price_to_tick(mstop, sf.tick_size, round_up=is_short)
        usable = _tg.stop_usable(mpos, mstop)
        if not usable and pos.stop is None:
            if not leg_naked:
                reasons.setdefault(key, _ZR.SAFETY_NAKED)
            continue
        eff = (
            pos.stop.stop_price
            if key in unres and pos.stop is not None
            else (mstop if usable else (pos.stop.stop_price if pos.stop else None))
        )
        if sizing_mode != "deposit_share":
            if eff is not None and coord._liquidation_violated(pos, eff):
                reasons.setdefault(key, _ZR.LIQUIDATION_VIOLATION)
            if (
                key in opened
                and pos.margin_type == "ISOLATED"
                and (eff is not None or not leg_naked)
            ):
                req = (
                    Decimal(2) * abs(pos.qty) * abs(pos.entry_price - eff) * (1 + coord._fee_buffer)
                    if eff is not None
                    else None
                )
                if req is None or pos.isolated_margin is None or pos.isolated_margin < req:
                    reasons.setdefault(key, _ZR.ISOLATED_MARGIN_SHORTFALL)
    if not reasons:
        return results
    if flattened_reasons is not None:
        flattened_reasons.update(reasons)

    zeros = [
        _tg.flat_target(k, verified.positions[k].leverage, zero_reason=reasons[k])
        for k in sorted(reasons, key=lambda x: (x.symbol, x.pos_side.value))
        if k in verified.positions and verified.positions[k].qty != 0
    ]
    if zeros:
        bound = await bind_plan(
            coord, aid, zeros, _plan(verified, zeros), verified, active_trade_cache
        )
        results.extend(await coord._executor.submit(bound, client=client))
    reason = ",".join(f"{k.symbol}:{k.pos_side.value}" for k in reasons)
    await coord._app_flags.set_flag("degraded", f"{aid}:unprotected-entry-flattened:{reason}")
    sa, sr_f = safe_fragment(aid), safe_fragment(reason)
    ek = f"unsafe:{sa}:{safe_fragment(master.event_time, 'snapshot')}:{sr_f}"
    msg, sev = f"Follower {sa}: небезопасный вход закрыт ({sr_f}).", NotificationSeverity.CRITICAL
    await coord._notify(msg, event_key=ek, account_id=aid, kind="risk.unsafe_flatten", severity=sev)
    return results
