"""Plan context binding, sizing-basis persistence, and post-execution safety convergence."""

from __future__ import annotations

import json
from collections.abc import Awaitable, Callable
from contextlib import suppress
from dataclasses import replace as dc_replace
from decimal import Decimal
from typing import Any

from copytradeaster.domain.models import (
    AccountState,
    ActionKind,
    ExecutionAction,
    ExecutionPlan,
    PositionKey,
    PositionState,
    PosSide,
    TargetPosition,
    TargetState,
    ZeroReason,
    isolated_collateral,
)
from copytradeaster.logging_utils import safe_fragment
from copytradeaster.master.projector import MasterState
from copytradeaster.notifications.models import NotificationSeverity
from copytradeaster.storage.repositories import (
    CommandRepo,
    CopyTradeRepo,
    SettingsRepo,
    SyncBasisRepo,
)
from copytradeaster.trading.executor import Executor, command_key_of
from copytradeaster.trading.planner import build_plan, quantize_price_to_tick
from copytradeaster.trading.target_builder import is_short_leg, symbol_allowed


def canonical_target(t: TargetPosition) -> str:
    payload: dict[str, Any] = {
        "qty": str(t.qty),
        "stop_price": None if t.stop_price is None else str(t.stop_price),
        "tp_price": None if t.tp_price is None else str(t.tp_price),
        "stop_type": t.stop_type,
        "tp_type": t.tp_type,
        "leverage": t.leverage,
        "margin_type": t.margin_type,
        "hold_flat_until_episode_end": t.hold_flat_until_episode_end,
        "zero_reason": None if t.zero_reason is None else t.zero_reason.value,
    }
    if t.target_isolated_margin is not None:
        payload["target_isolated_margin"] = str(t.target_isolated_margin)
    if t.allow_naked:
        payload["allow_naked"] = True
    return json.dumps(
        payload,
        sort_keys=True,
        separators=(",", ":"),
    )


def targets_at_actual_qty(
    targets: list[TargetPosition], actual: AccountState
) -> list[TargetPosition]:
    adjusted: list[TargetPosition] = []
    for target in targets:
        position = actual.positions.get(target.key)
        qty = position.qty if position is not None else Decimal(0)
        adjusted.append(dc_replace(target, qty=qty))
    return adjusted


def action_actual_drifted(
    action: ExecutionAction, actual: AccountState, target: TargetPosition
) -> bool:
    """Return whether a previously confirmed action's effect is absent on the exchange."""
    position = actual.positions.get(target.key)
    kind = action.kind
    if kind == ActionKind.SET_MARGIN_TYPE:
        return actual.symbol_margin_types.get(action.symbol) != target.margin_type
    if kind == ActionKind.SET_LEVERAGE:
        return position is None or position.leverage != target.leverage
    if kind == ActionKind.ADJUST_MARGIN:
        actual_collateral = isolated_collateral(position) if position is not None else None
        if actual_collateral is None or target.target_isolated_margin is None:
            return False
        wanted_delta = Decimal(action.payload.get("amount", "0"))
        if wanted_delta <= 0:
            return False
        is_add = str(action.payload.get("type", "1")) == "1"
        if is_add:
            return target.target_isolated_margin - actual_collateral >= wanted_delta
        return actual_collateral - target.target_isolated_margin >= wanted_delta
    if kind == ActionKind.MARKET_OPEN:
        return position is None or abs(position.qty) < abs(target.qty)
    if kind == ActionKind.MARKET_CLOSE:
        return position is not None and abs(position.qty) > abs(target.qty)
    if kind in (ActionKind.PLACE_STOP, ActionKind.PLACE_TP):
        current = None
        if position is not None:
            current = position.stop if kind == ActionKind.PLACE_STOP else position.take_profit
        wanted = Decimal(action.payload["stopPrice"])
        return current is None or current.stop_price != wanted
    if kind == ActionKind.CANCEL_ORDER:
        old_coid = action.replaces_client_order_id or action.payload.get("origClientOrderId")
        if old_coid is None:
            return False
        if position is not None and any(
            prot is not None and prot.client_order_id == old_coid
            for prot in (position.stop, position.take_profit)
        ):
            return True
        for raw in actual.open_orders:
            if not isinstance(raw, dict):
                continue
            if raw.get("client_order_id", raw.get("clientOrderId")) == old_coid:
                return True
    return False


async def _resolve_trade_id(
    trades: CopyTradeRepo,
    symbol: str,
    pos_side_value: str,
    active_trade_cache: dict[PositionKey, int | None] | None = None,
) -> int | None:
    if active_trade_cache is not None:
        try:
            key = PositionKey(symbol=symbol, pos_side=PosSide(pos_side_value))
        except ValueError:
            key = None
        if key is not None and key in active_trade_cache:
            cached = active_trade_cache[key]
            if cached is not None:
                return cached
    row = await trades.active_trade(symbol, pos_side_value)
    if row is not None:
        trade_id = int(row["trade_id"])
        if active_trade_cache is not None:
            with suppress(ValueError):
                active_trade_cache[PositionKey(symbol=symbol, pos_side=PosSide(pos_side_value))] = (
                    trade_id
                )
        return trade_id
    row = await trades.latest_trade(symbol, pos_side_value)
    return int(row["trade_id"]) if row is not None else None


async def bind_plan_context(
    account_id: str,
    targets: list[TargetPosition],
    plan: ExecutionPlan,
    actual: AccountState,
    *,
    basis: SyncBasisRepo | None,
    trades: CopyTradeRepo,
    commands: CommandRepo,
    active_trade_cache: dict[PositionKey, int | None] | None = None,
) -> ExecutionPlan:
    """Attach per-action trade attribution and idempotency revision to a plan."""
    target_by_leg = {(t.key.symbol, t.key.pos_side.value): t for t in targets}
    actions_by_leg: dict[tuple[str, str], list[tuple[int, ExecutionAction, int | None]]] = {}
    action_trade_ids: dict[int, int | None] = {}
    resolved_legs: dict[tuple[str, str], int | None] = {}
    for index, action in enumerate(plan.actions):
        pos_side_raw = str(action.payload.get("positionSide", action.position_side.value))
        leg_key = (action.symbol, pos_side_raw)
        if leg_key not in resolved_legs:
            resolved_legs[leg_key] = await _resolve_trade_id(
                trades, action.symbol, pos_side_raw, active_trade_cache
            )
        trade_id = resolved_legs[leg_key]
        action_trade_ids[index] = trade_id
        actions_by_leg.setdefault(leg_key, []).append((index, action, trade_id))

    issued_revisions: dict[tuple[str, str], int] = {}
    for leg, t in target_by_leg.items():
        leg_actions = actions_by_leg.get(leg, [])
        if not leg_actions:
            continue
        canonical = canonical_target(t)
        row = await basis.get(account_id, leg[0], leg[1]) if basis else None
        if row is None or row["issued_target"] != canonical:
            issued_revisions[leg] = (
                await basis.bump_revision(account_id, leg[0], leg[1], canonical)
                if basis is not None
                else 0
            )
            continue

        revision = int(row["revision"])
        drifted_confirmed = False
        for _index, action, trade_id in leg_actions:
            candidate = dc_replace(
                action,
                trade_id=trade_id if trade_id is not None else plan.trade_id,
                revision=revision,
            )
            key = command_key_of(plan, candidate)
            cmd_row = await commands.get(key)
            if (
                cmd_row is not None
                and str(cmd_row["status"]) == "CONFIRMED"
                and action_actual_drifted(action, actual, t)
            ):
                drifted_confirmed = True
                break
        if drifted_confirmed and basis is not None:
            revision = await basis.bump_revision(account_id, leg[0], leg[1], canonical)
        issued_revisions[leg] = revision

    new_actions: list[ExecutionAction] = []
    for index, action in enumerate(plan.actions):
        pos_side_raw = str(action.payload.get("positionSide", action.position_side.value))
        trade_id = action_trade_ids[index]
        new_actions.append(
            dc_replace(
                action,
                trade_id=trade_id if trade_id is not None else plan.trade_id,
                revision=issued_revisions.get((action.symbol, pos_side_raw), 0),
            )
        )
    return dc_replace(plan, actions=new_actions)


async def persist_refs(
    account_id: str,
    targets: list[TargetPosition],
    *,
    failed: bool = False,
    failed_keys: set[PositionKey] | None = None,
    master: MasterState,
    basis: SyncBasisRepo | None,
) -> None:
    """Update persisted sizing basis per converged leg despite unrelated action failures."""
    if basis is None:
        return
    if failed_keys is None and failed:
        return
    for t in targets:
        key = t.key
        if failed_keys is not None and key in failed_keys:
            continue
        if t.qty == 0:
            mpos = master.positions.get(key)
            master_still_open = mpos is not None and mpos.qty != 0
            if (
                t.hold_flat_until_episode_end
                and t.zero_reason
                in (ZeroReason.EXTERNAL_FOLLOWER_CLOSE, ZeroReason.OWN_PROTECTIVE_FILLED)
                and master_still_open
            ):
                continue
            if (
                t.hold_flat_until_episode_end
                and t.zero_reason is ZeroReason.PROPORTIONAL_REDUCTION_DUST
                and master_still_open
            ):
                await basis.mark_zero_target(account_id, key.symbol, key.pos_side.value)
            else:
                await basis.clear(account_id, key.symbol, key.pos_side.value)
            continue
        mpos = master.positions.get(key)
        if mpos is not None:
            ref_abs = abs(mpos.qty)
            row = await basis.get(account_id, key.symbol, key.pos_side.value)
            if (
                t.preserve_master_ref
                and row is not None
                and Decimal(str(row["master_ref_abs"])) > 0
            ):
                continue
            if row is None or Decimal(str(row["master_ref_abs"])) != ref_abs:
                await basis.upsert_ref(account_id, key.symbol, key.pos_side.value, ref_abs)


async def post_execution_converge(
    *,
    account_id: str,
    client: Any,
    master: MasterState,
    targets: list[TargetPosition],
    executed_plan: ExecutionPlan,
    executed_results: list,
    snapshot_fn: Callable[[], Awaitable[AccountState]],
    observe_closes_fn: Callable[[AccountState], Awaitable[None]],
    bind_plan_fn: Callable[[list[TargetPosition], ExecutionPlan, AccountState], Awaitable[Any]],
    filters_provider: Callable[[], dict[str, Any]],
    coid_factory: Callable[[], Any],
    executor: Executor,
    app_flags: SettingsRepo,
    notify_fn: Callable[..., Awaitable[None]],
    stop_usable_fn: Callable[[PositionState, Decimal | None], bool],
    liquidation_violated_fn: Callable[[PositionState, Decimal], bool],
    fee_buffer: Decimal,
    whitelist: set[str],
    working_type: str,
    allow_naked_positions: bool = False,
    allow_dynamic_symbols: bool = False,
    sizing_mode: str = "stop_risk",
    flattened_reasons: dict[PositionKey, ZeroReason] | None = None,
) -> list:
    """Synchronously protect the authoritative post-fill remainder or flatten unsafe entries."""
    actual = await snapshot_fn()
    await observe_closes_fn(actual)
    adjusted = targets_at_actual_qty(targets, actual)
    protection_plan = build_plan(
        actual,
        TargetState(account_id=account_id, targets=adjusted),
        filters_provider(),
        coid_factory(),
        working_type=working_type,
    )
    protection_plan = dc_replace(
        protection_plan,
        actions=[
            dc_replace(action, depends_on_action_id=None)
            if action.depends_on_action_id is not None
            else action
            for action in protection_plan.actions
            if action.kind in (ActionKind.PLACE_STOP, ActionKind.PLACE_TP, ActionKind.CANCEL_ORDER)
        ],
    )
    results: list = []
    if protection_plan.actions:
        protection_plan = await bind_plan_fn(adjusted, protection_plan, actual)
        results.extend(await executor.submit(protection_plan, client=client))
        verified = await snapshot_fn()
        await observe_closes_fn(verified)
        verified_targets = targets_at_actual_qty(targets, verified)
        verification = build_plan(
            verified,
            TargetState(account_id=account_id, targets=verified_targets),
            filters_provider(),
            coid_factory(),
            working_type=working_type,
        )
    else:
        verified = actual
        verification = protection_plan
    unresolved_stop_keys = {
        PositionKey(
            action.symbol,
            PosSide(action.payload.get("positionSide", PosSide.BOTH.value)),
        )
        for action in verification.actions
        if action.kind == ActionKind.PLACE_STOP
    }
    opened_keys = {
        PositionKey(
            action.symbol,
            PosSide(action.payload.get("positionSide", PosSide.BOTH.value)),
        )
        for action, result in zip(executed_plan.actions, executed_results, strict=True)
        if action.kind == ActionKind.MARKET_OPEN and result.status == "CONFIRMED"
    }

    def _has_full_working_stop(pos: PositionState | None) -> bool:
        if pos is None or pos.qty == 0 or pos.stop is None:
            return False
        if pos.stop.close_position:
            return True
        return pos.stop.orig_qty >= abs(pos.qty)

    safety_reasons: dict[PositionKey, ZeroReason] = {
        key: ZeroReason.SAFETY_UNPROTECTED_ENTRY
        for key in (opened_keys & unresolved_stop_keys)
        if not _has_full_working_stop(verified.positions.get(key))
    }
    target_by_key = {target.key: target for target in targets}
    filters_by_symbol = filters_provider()
    for key, pos in verified.positions.items():
        if pos.qty == 0 or not symbol_allowed(
            key.symbol,
            whitelist,
            filters_by_symbol,
            allow_dynamic_symbols=allow_dynamic_symbols,
        ):
            continue
        mpos = master.positions.get(key)
        if mpos is None or mpos.qty == 0:
            continue
        desired_mode = target_by_key.get(key)
        leg_allow_naked = allow_naked_positions or (
            desired_mode is not None and desired_mode.allow_naked
        )
        if (
            key in opened_keys
            and desired_mode is not None
            and pos.margin_type != desired_mode.margin_type
        ):
            safety_reasons.setdefault(key, ZeroReason.MARGIN_MODE_VIOLATION)
            continue
        master_stop = mpos.stop.stop_price if mpos.stop else None
        sym_filters = filters_by_symbol.get(key.symbol)
        if master_stop is not None and sym_filters is not None:
            master_stop = quantize_price_to_tick(
                master_stop, sym_filters.tick_size, round_up=is_short_leg(mpos)
            )
        if not stop_usable_fn(mpos, master_stop) and pos.stop is None:
            if not leg_allow_naked:
                safety_reasons.setdefault(key, ZeroReason.SAFETY_NAKED)
            continue
        effective = (
            pos.stop.stop_price
            if key in unresolved_stop_keys and pos.stop is not None
            else (
                master_stop
                if stop_usable_fn(mpos, master_stop)
                else (pos.stop.stop_price if pos.stop is not None else None)
            )
        )
        if sizing_mode != "deposit_share":
            if effective is not None and liquidation_violated_fn(pos, effective):
                safety_reasons.setdefault(key, ZeroReason.LIQUIDATION_VIOLATION)
            if (
                key in opened_keys
                and pos.margin_type == "ISOLATED"
                and (effective is not None or not leg_allow_naked)
            ):
                required = (
                    Decimal(2) * abs(pos.qty) * abs(pos.entry_price - effective) * (1 + fee_buffer)
                    if effective is not None
                    else None
                )
                if (
                    required is None
                    or pos.isolated_margin is None
                    or pos.isolated_margin < required
                ):
                    safety_reasons.setdefault(key, ZeroReason.ISOLATED_MARGIN_SHORTFALL)
    if not safety_reasons:
        return results

    if flattened_reasons is not None:
        flattened_reasons.update(safety_reasons)

    zero_targets = [
        TargetPosition(
            key=key,
            qty=Decimal(0),
            stop_price=None,
            tp_price=None,
            leverage=verified.positions[key].leverage,
            hold_flat_until_episode_end=False,
            zero_reason=safety_reasons[key],
        )
        for key in sorted(safety_reasons, key=lambda k: (k.symbol, k.pos_side.value))
        if key in verified.positions and verified.positions[key].qty != 0
    ]
    if zero_targets:
        close_plan = build_plan(
            verified,
            TargetState(account_id=account_id, targets=zero_targets),
            filters_provider(),
            coid_factory(),
            working_type=working_type,
        )
        close_plan = await bind_plan_fn(zero_targets, close_plan, verified)
        results.extend(await executor.submit(close_plan, client=client))
    reason = ",".join(f"{key.symbol}:{key.pos_side.value}" for key in safety_reasons)
    await app_flags.set_flag("degraded", f"{account_id}:unprotected-entry-flattened:{reason}")
    safe_account = safe_fragment(account_id)
    safe_reason = safe_fragment(reason)
    master_stamp = safe_fragment(master.event_time, "snapshot")
    await notify_fn(
        f"Follower {safe_account}: небезопасный вход закрыт ({safe_reason}).",
        event_key=f"unsafe:{safe_account}:{master_stamp}:{safe_reason}",
        account_id=account_id,
        kind="risk.unsafe_flatten",
        severity=NotificationSeverity.CRITICAL,
    )
    return results


__all__ = [
    "action_actual_drifted",
    "bind_plan_context",
    "canonical_target",
    "persist_refs",
    "post_execution_converge",
    "targets_at_actual_qty",
]
