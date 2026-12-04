"""Post-open isolated-margin parity, liquidation reporting, and unsafe-entry latches."""

from __future__ import annotations

from collections.abc import Mapping
from decimal import Decimal
from typing import TYPE_CHECKING

from copytradeaster.domain import models as dm
from copytradeaster.logging_utils import get_logger, safe_fragment
from copytradeaster.master.projector import MasterState
from copytradeaster.notifications.models import NotificationSeverity
from copytradeaster.trading import coordinator_notify as _cn
from copytradeaster.trading import post_execution as _pe
from copytradeaster.trading import target_builder as _tb
from copytradeaster.trading.planner import build_plan, quantize_price_to_tick

if TYPE_CHECKING:
    from copytradeaster.trading.coordinator import Coordinator, FollowerRuntime

log = get_logger(__name__)
_UNSAFE_LATCH_REASONS = frozenset(
    {
        dm.ZeroReason.SAFETY_UNPROTECTED_ENTRY,
        dm.ZeroReason.LIQUIDATION_VIOLATION,
        dm.ZeroReason.ISOLATED_MARGIN_SHORTFALL,
        dm.ZeroReason.MARGIN_MODE_VIOLATION,
    }
)


def _action_key(action: dm.ExecutionAction) -> dm.PositionKey:
    return dm.PositionKey(
        action.symbol,
        dm.PosSide(action.payload.get("positionSide", action.position_side.value)),
    )


def collect_failed_ref_keys(
    plan: dm.ExecutionPlan,
    plan_results: list,
    targets: list[dm.TargetPosition],
    safety_flattened: Mapping[dm.PositionKey, dm.ZeroReason],
) -> set[dm.PositionKey]:
    failed: set[dm.PositionKey] = set(safety_flattened)
    for action, result in zip(plan.actions, plan_results, strict=True):
        if result.status == "CONFIRMED":
            continue
        if action.kind in (dm.ActionKind.SET_MARGIN_TYPE, dm.ActionKind.SET_LEVERAGE):
            failed.update(t.key for t in targets if t.key.symbol == action.symbol)
        elif action.kind in (dm.ActionKind.MARKET_OPEN, dm.ActionKind.MARKET_CLOSE):
            failed.add(_action_key(action))
    return failed


def collect_confirmed_open_keys(
    plan: dm.ExecutionPlan,
    plan_results: list,
    safety_flattened: Mapping[dm.PositionKey, dm.ZeroReason],
) -> set[dm.PositionKey]:
    return {
        _action_key(action)
        for action, result in zip(plan.actions, plan_results, strict=True)
        if action.kind == dm.ActionKind.MARKET_OPEN and result.status == "CONFIRMED"
    } - set(safety_flattened)


async def report_post_open_deposit_share_liquidation(
    coord: Coordinator,
    fr: FollowerRuntime,
    master: MasterState,
    opened_keys: set[dm.PositionKey],
    *,
    active_trade_cache: dict[dm.PositionKey, int | None] | None = None,
    verified: dm.AccountState | None = None,
) -> None:
    """Warn without flattening when Deposit Share liquidation breaches the leader SL."""
    if not opened_keys:
        return
    if verified is None:
        verified = await coord._snapshot(fr)
        await _pe.observe_closes(coord, fr.account_id, master, verified, active_trade_cache)
    filters_by_symbol = coord._filters_provider()
    breaches: list[str] = []
    for key in sorted(opened_keys, key=lambda k: (k.symbol, k.pos_side.value)):
        pos = verified.positions.get(key)
        mpos = master.positions.get(key)
        if pos is None or pos.qty == 0 or mpos is None or mpos.qty == 0:
            continue
        master_stop = mpos.stop.stop_price if mpos.stop else None
        if master_stop is not None and (sf := filters_by_symbol.get(key.symbol)) is not None:
            master_stop = quantize_price_to_tick(
                master_stop, sf.tick_size, round_up=_tb.is_short_leg(mpos)
            )
        effective = (
            master_stop
            if coord._stop_usable(mpos, master_stop)
            else (pos.stop.stop_price if pos.stop is not None else None)
        )
        if effective is not None and _tb.liquidation_violated(pos, effective, Decimal(0)):
            log.warning(
                "[%s] %s:%s liquidation %s breaches leader stop %s; holding 1:1 (no flatten)",
                fr.account_id,
                key.symbol,
                key.pos_side.value,
                pos.liquidation_price,
                effective,
            )
            breaches.append(f"{key.symbol}:{key.pos_side.value}")
    if not breaches:
        return
    reason = ",".join(breaches)
    sa, sr_f = safe_fragment(fr.account_id), safe_fragment(reason)
    stamp = safe_fragment(master.event_time, "snapshot")
    await coord._notify(
        f"Follower {sa}: ликвидация ближе стопа лидера ({sr_f}); "
        "позиция оставлена 1:1, как у лидера.",
        event_key=f"liq-beyond-stop:{sa}:{stamp}:{sr_f}",
        account_id=fr.account_id,
        kind="risk.liquidation_beyond_stop",
        severity=NotificationSeverity.WARN,
    )


async def _active_trade_id(
    coord: Coordinator,
    key: dm.PositionKey,
    active_trade_cache: dict[dm.PositionKey, int | None] | None,
) -> int | None:
    if active_trade_cache is not None and key in active_trade_cache:
        return active_trade_cache[key]
    active = await coord._trades.active_trade(key.symbol, key.pos_side.value)
    return int(active["trade_id"]) if active is not None else None


async def record_unsafe_entry_latches(
    coord: Coordinator,
    account_id: str,
    master: MasterState,
    flattened_reasons: Mapping[dm.PositionKey, dm.ZeroReason],
    *,
    active_trade_cache: dict[dm.PositionKey, int | None] | None = None,
) -> None:
    filters_by_symbol = coord._filters_provider()
    for key, zero_reason in flattened_reasons.items():
        if zero_reason not in _UNSAFE_LATCH_REASONS:
            continue
        trade_id = await _active_trade_id(coord, key, active_trade_cache)
        mpos = master.positions.get(key)
        stop_level = mpos.stop.stop_price if mpos is not None and mpos.stop is not None else None
        if (
            stop_level is not None
            and mpos is not None
            and (sf := filters_by_symbol.get(key.symbol)) is not None
        ):
            stop_level = quantize_price_to_tick(
                stop_level, sf.tick_size, round_up=_tb.is_short_leg(mpos)
            )
        coord._unsafe_entry_latches[(account_id, key)] = (trade_id, stop_level, zero_reason)


async def unsafe_entry_skip_reason(
    coord: Coordinator,
    account_id: str,
    key: dm.PositionKey,
    stop_level: Decimal | None,
    *,
    active_trade_cache: dict[dm.PositionKey, int | None] | None = None,
) -> dm.SkipReason | None:
    entry = coord._unsafe_entry_latches.get((account_id, key))
    if entry is None:
        return None
    latched_trade_id, latched_stop, zero_reason = entry
    current_trade_id = await _active_trade_id(coord, key, active_trade_cache)
    if current_trade_id != latched_trade_id or stop_level != latched_stop:
        coord._unsafe_entry_latches.pop((account_id, key), None)
        return None
    if zero_reason in (
        dm.ZeroReason.LIQUIDATION_VIOLATION,
        dm.ZeroReason.ISOLATED_MARGIN_SHORTFALL,
    ):
        return dm.SkipReason.INSUFFICIENT_MARGIN
    if zero_reason is dm.ZeroReason.MARGIN_MODE_VIOLATION:
        return dm.SkipReason.MARGIN_TYPE_MISMATCH
    return dm.SkipReason.NO_STOP


async def sync_post_open_isolated_margin(
    coord: Coordinator,
    fr: FollowerRuntime,
    master: MasterState,
    policy: dm.RiskPolicy,
    *,
    master_fresh: bool | None = None,
    active_trade_cache: dict[dm.PositionKey, int | None] | None = None,
    actual: dm.AccountState | None = None,
) -> list:
    """Apply isolated-margin parity top-ups immediately after a MARKET_OPEN fill."""
    if actual is None:
        actual = await coord._snapshot(fr)
    post_targets, _ = await coord.targets_for(
        fr.account_id,
        master,
        actual,
        policy,
        client=fr.client,
        master_fresh=master_fresh,
        active_trade_cache=active_trade_cache,
        margin_sync_only=True,
    )
    post_plan = build_plan(
        actual,
        dm.TargetState(account_id=fr.account_id, targets=post_targets),
        coord._filters_provider(),
        coord._coid_factory(),
        working_type=coord._working_type,
        margin_sync_min_delta_usdt=coord._margin_sync_min_delta_usdt,
    )
    margin_actions = [a for a in post_plan.actions if a.kind == dm.ActionKind.ADJUST_MARGIN]
    if not margin_actions:
        return []
    margin_plan = dm.ExecutionPlan(fr.account_id, master.event_time, margin_actions)
    margin_plan = await _pe.bind_plan(
        coord, fr.account_id, post_targets, margin_plan, actual, active_trade_cache
    )
    log.info(
        "[%s] post-open isolated margin parity plan: %s",
        fr.account_id,
        [
            (a.symbol, a.position_side.value, a.payload.get("type"), a.payload.get("amount"))
            for a in margin_plan.actions
        ],
    )
    margin_results = await coord._executor.submit(margin_plan, client=fr.client)
    await _cn.notify_command_results(coord, fr.account_id, margin_results)
    return margin_results


async def finalize_recompute_plan(
    coord: Coordinator,
    fr: FollowerRuntime,
    master: MasterState,
    policy: dm.RiskPolicy,
    actual: dm.AccountState,
    targets: list[dm.TargetPosition],
    plan: dm.ExecutionPlan,
    *,
    eff_fresh: bool,
    cache: dict[dm.PositionKey, int | None],
) -> int:
    """Execute plan, run post-fill convergence, persist refs, and apply deposit-share parity."""
    aid = fr.account_id
    plan = await _pe.bind_plan(coord, aid, targets, plan, actual, cache)
    plan_results = await coord._executor.submit(plan, client=fr.client)
    results = list(plan_results)
    safety_flattened: dict[dm.PositionKey, dm.ZeroReason] = {}
    converge_snaps: list[dm.AccountState] = []
    fill_kinds = (dm.ActionKind.MARKET_OPEN, dm.ActionKind.MARKET_CLOSE)
    if any(
        a.kind in fill_kinds and r.status == "CONFIRMED"
        for a, r in zip(plan.actions, plan_results, strict=True)
    ):
        syms = {s for a in plan.actions if (s := str(a.symbol or "").strip().upper())}
        cur = coord._snapshot_scope.get()
        tok = coord._snapshot_scope.set((set(cur) | syms) if cur else (syms or None))
        try:
            more = await coord._post_execution_converge(
                fr,
                master,
                targets,
                plan,
                plan_results,
                active_trade_cache=cache,
                flattened_reasons=safety_flattened,
                out_snapshot=converge_snaps,
            )
            results.extend(more)
        finally:
            coord._snapshot_scope.reset(tok)
    await _cn.notify_command_results(coord, aid, results)
    failed_keys = collect_failed_ref_keys(plan, plan_results, targets, safety_flattened)
    await _pe.persist_refs(
        aid,
        targets,
        failed=bool(failed_keys),
        failed_keys=failed_keys,
        master=master,
        basis=coord._basis,
    )
    opened = collect_confirmed_open_keys(plan, plan_results, safety_flattened)
    if coord._sizing_mode == "deposit_share" and opened:
        post_snap = converge_snaps[-1] if (converge_snaps and not safety_flattened) else None
        margin_results = await coord._sync_post_open_isolated_margin(
            fr,
            master,
            policy,
            master_fresh=eff_fresh,
            active_trade_cache=cache,
            actual=post_snap,
        )
        results.extend(margin_results)
        verified_liq = post_snap if (not margin_results and post_snap is not None) else None
        await coord._report_post_open_deposit_share_liquidation(
            fr, master, opened, active_trade_cache=cache, verified=verified_liq
        )
    if safety_flattened:
        await coord._record_unsafe_entry_latches(
            aid, master, safety_flattened, active_trade_cache=cache
        )
    return len(results)
