"""Auto-reentry on stop-out and manual Re-Entry Prompt emission for Coordinator."""

from __future__ import annotations

from datetime import UTC, datetime
from decimal import Decimal
from typing import TYPE_CHECKING, Any

from copytradeaster.domain import models as dm
from copytradeaster.domain.coercion import as_utc_datetime
from copytradeaster.logging_utils import get_logger, safe_fragment
from copytradeaster.master.projector import MasterState
from copytradeaster.notifications.models import NotificationSeverity
from copytradeaster.notifications.trade_cards import format_reentry_prompt
from copytradeaster.trading.external_close import ExternalCloseCause
from copytradeaster.trading.target_builder import SkipRecord, resolve_deposit_share, stop_usable

if TYPE_CHECKING:
    from copytradeaster.trading.coordinator import Coordinator

log = get_logger(__name__)
_AUTO_REENTRY_CAUSES = frozenset(
    {ExternalCloseCause.SL.value, ExternalCloseCause.LIQUIDATION.value}
)


async def _resolve_reentry_candidate(
    coord: Coordinator,
    account_id: str,
    master: MasterState,
    actual: dm.AccountState,
    skip: SkipRecord,
    active_trade_cache: dict[dm.PositionKey, int | None] | None,
) -> tuple[dm.PositionKey, dm.PositionState, int, Any] | None:
    if skip.reason is not dm.SkipReason.OWN_PROTECTIVE_FILLED or coord._basis is None:
        return None
    key = dm.PositionKey(skip.symbol, skip.pos_side)
    master_pos = master.positions.get(key)
    if master_pos is None or master_pos.qty == 0:
        return None
    follower_pos = actual.positions.get(key)
    if follower_pos is not None and follower_pos.qty != 0:
        return None
    trade_id = skip.trade_id
    if trade_id is None:
        if active_trade_cache is not None and key in active_trade_cache:
            trade_id = active_trade_cache[key]
        else:
            active = await coord._trades.active_trade(key.symbol, key.pos_side.value)
            trade_id = int(active["trade_id"]) if active is not None else None
    if trade_id is None:
        return None
    obs = await coord._basis.episode_observation(
        account_id, key.symbol, key.pos_side.value, trade_id
    )
    if obs is None or bool(obs["external_close_blocked"]) or not bool(obs["own_protective_filled"]):
        return None
    return key, master_pos, trade_id, obs


async def _reentry_stop_ready(
    coord: Coordinator,
    account_id: str,
    key: dm.PositionKey,
    master_pos: dm.PositionState,
    trade_id: int,
    actual: dm.AccountState,
    mark_prices_fn: Any,
    *,
    label: str,
) -> bool:
    if master_pos.stop is None:
        if not coord._allow_naked_positions:
            log.info(
                "%s deferred (missing leader SL; allow_naked_positions=false)"
                " account_id=%s symbol=%s side=%s trade_id=%s",
                label,
                safe_fragment(account_id),
                safe_fragment(key.symbol),
                key.pos_side.value,
                trade_id,
            )
            return False
        return True
    venue_mark: Decimal | None = actual.symbol_mark_prices.get(key.symbol)
    if callable(mark_prices_fn):
        try:
            marks = await mark_prices_fn([key.symbol])
            if isinstance(marks, dict) and (raw_mark := marks.get(key.symbol)) is not None:
                venue_mark = Decimal(str(raw_mark))
        except Exception:
            pass
    if not stop_usable(master_pos, master_pos.stop.stop_price, venue_mark_price=venue_mark):
        log.info(
            "%s deferred (breached leader SL) account_id=%s symbol=%s"
            " side=%s trade_id=%s leader_sl=%s",
            label,
            safe_fragment(account_id),
            safe_fragment(key.symbol),
            key.pos_side.value,
            trade_id,
            dm.format_money(master_pos.stop.stop_price),
        )
        return False
    return True


async def maybe_auto_reentry_on_stop_out(
    coord: Coordinator,
    account_id: str,
    master: MasterState,
    actual: dm.AccountState,
    policy: dm.RiskPolicy,
    skips: list[SkipRecord],
    *,
    client: Any | None = None,
    active_trade_cache: dict[dm.PositionKey, int | None] | None = None,
    now: datetime | None = None,
) -> bool:
    """Clear the own-protective latch on proven SL/LIQUIDATION closes within cap and cooldown."""
    if coord._basis is None or coord._auto_reentry_max_attempts_per_episode <= 0:
        return False
    if not master.stream_is_live or not policy.enabled or not await coord._entries_allowed(policy):
        return False
    now_dt = now if now is not None else datetime.now(UTC)
    mark_prices_fn = getattr(client, "mark_prices", None) if client is not None else None
    cleared_any = False
    for skip in skips:
        cand = await _resolve_reentry_candidate(
            coord, account_id, master, actual, skip, active_trade_cache
        )
        if cand is None:
            continue
        key, master_pos, trade_id, obs = cand
        cause = str(obs["own_protective_cause"] or ExternalCloseCause.SL.value).upper()
        if cause not in _AUTO_REENTRY_CAUSES:
            continue
        generation = int(obs["reentry_generation"] or 0)
        max_attempts = coord._auto_reentry_max_attempts_per_episode
        if generation >= max_attempts:
            log.info(
                "auto-reentry cap reached (%d/%d) account_id=%s symbol=%s side=%s trade_id=%s",
                generation,
                max_attempts,
                safe_fragment(account_id),
                safe_fragment(key.symbol),
                key.pos_side.value,
                trade_id,
            )
            continue
        if coord._reentry_prompts is not None:
            latest_prompt = await coord._reentry_prompts.latest_for_leg(
                account_id, key.symbol, key.pos_side.value, trade_id
            )
            if (
                latest_prompt is not None
                and latest_prompt.status == "SKIPPED"
                and latest_prompt.generation >= generation
            ):
                log.info(
                    "auto-reentry suppressed (operator skipped generation=%d)"
                    " account_id=%s symbol=%s side=%s trade_id=%s",
                    generation,
                    safe_fragment(account_id),
                    safe_fragment(key.symbol),
                    key.pos_side.value,
                    trade_id,
                )
                continue
        if (
            coord._auto_reentry_cooldown_s > 0
            and (latched_at := as_utc_datetime(obs["updated_at"]))
            and (now_dt - latched_at).total_seconds() < coord._auto_reentry_cooldown_s
        ):
            continue
        if not await _reentry_stop_ready(
            coord,
            account_id,
            key,
            master_pos,
            trade_id,
            actual,
            mark_prices_fn,
            label="auto-reentry",
        ):
            continue
        if not await coord._basis.clear_episode_reentry_block(
            account_id, key.symbol, key.pos_side.value, trade_id
        ):
            continue
        cleared_any = True
        attempt = generation + 1
        sa, ss, sp = (
            safe_fragment(account_id),
            safe_fragment(key.symbol),
            safe_fragment(key.pos_side.value),
        )
        log.info(
            "auto-reentry triggered (%d/%d) account_id=%s symbol=%s side=%s trade_id=%s cause=%s",
            attempt,
            max_attempts,
            sa,
            ss,
            sp,
            trade_id,
            cause,
        )
        await coord._notify(
            f"Follower {sa}: авто-перезаход {ss} ({sp}) после {cause} "
            f"(попытка {attempt}/{max_attempts}); лидер всё ещё держит позицию.",
            event_key=f"auto-reentry:{sa}:{ss}:{sp}:{trade_id}:g{attempt}",
            account_id=account_id,
            kind="risk.auto_reentry",
            severity=NotificationSeverity.INFO,
        )
    return cleared_any


async def maybe_emit_reentry_prompts(
    coord: Coordinator,
    account_id: str,
    master: MasterState,
    actual: dm.AccountState,
    policy: dm.RiskPolicy,
    skips: list[SkipRecord],
    *,
    client: Any | None = None,
    active_trade_cache: dict[dm.PositionKey, int | None] | None = None,
    now: datetime | None = None,
) -> None:
    """Emit Re-Entry Prompts on valid stop-outs and refresh expired prompts on new terms."""
    if coord._basis is None or coord._reentry_prompts is None:
        return
    if not master.stream_is_live or not policy.enabled or not await coord._entries_allowed(policy):
        return
    now_dt = now if now is not None else datetime.now(UTC)
    mark_prices_fn = getattr(client, "mark_prices", None) if client is not None else None
    for skip in skips:
        cand = await _resolve_reentry_candidate(
            coord, account_id, master, actual, skip, active_trade_cache
        )
        if cand is None:
            continue
        key, master_pos, trade_id, obs = cand
        if not await _reentry_stop_ready(
            coord,
            account_id,
            key,
            master_pos,
            trade_id,
            actual,
            mark_prices_fn,
            label="reentry prompt",
        ):
            continue
        cause = str(obs["own_protective_cause"] or ExternalCloseCause.SL.value).upper()
        generation = int(obs["reentry_generation"] or 0)
        if (
            coord._auto_reentry_on_stop_out
            and coord._auto_reentry_max_attempts_per_episode > 0
            and cause in _AUTO_REENTRY_CAUSES
            and generation < coord._auto_reentry_max_attempts_per_episode
        ):
            continue
        leader_entry = (
            dm.format_money(master_pos.entry_price) if master_pos.entry_price > 0 else None
        )
        leader_sl = (
            dm.format_money(master_pos.stop.stop_price) if master_pos.stop is not None else None
        )
        leader_tp = (
            dm.format_money(master_pos.take_profit.stop_price)
            if master_pos.take_profit is not None
            else None
        )
        share = resolve_deposit_share(master, master_pos)
        deposit_share_str = dm.format_money(share) if share is not None else None

        latest = await coord._reentry_prompts.latest_for_leg(
            account_id, key.symbol, key.pos_side.value, trade_id
        )
        common_kw = dict(
            account_id=account_id,
            symbol=key.symbol,
            pos_side=key.pos_side.value,
            trade_id=trade_id,
            cause=cause,
            ttl_seconds=coord._reentry_prompt_ttl_s,
            leader_entry=leader_entry,
            leader_sl=leader_sl,
            leader_tp=leader_tp,
            deposit_share=deposit_share_str,
            now=now_dt,
        )
        if latest is None or generation > latest.generation:
            prompt, created = await coord._reentry_prompts.create_if_absent(
                generation=generation, **common_kw
            )
        elif (
            latest.status == "EXPIRED"
            or (latest.status == "PENDING" and latest.expires_at <= now_dt)
        ) and (leader_sl != latest.leader_sl or leader_entry != latest.leader_entry):
            prompt, created = await coord._reentry_prompts.create_refresh_prompt(
                min_generation=generation,
                allow_after_skip=False,
                reuse_pending_if_unchanged=True,
                **common_kw,
            )
        else:
            continue
        if not created:
            continue

        text = format_reentry_prompt(
            symbol=key.symbol,
            pos_side=key.pos_side.value,
            cause=cause,
            leader_entry=leader_entry,
            leader_sl=leader_sl,
            leader_tp=leader_tp,
            deposit_share=deposit_share_str,
        )
        sa, ss, sp = (
            safe_fragment(account_id),
            safe_fragment(key.symbol),
            safe_fragment(key.pos_side.value),
        )
        metadata = {
            "account_id": account_id,
            "symbol": key.symbol,
            "pos_side": key.pos_side.value,
            "trade_id": trade_id,
            "generation": prompt.generation,
            "cause": cause,
            "leader_entry": leader_entry,
            "leader_sl": leader_sl,
            "leader_tp": leader_tp,
            "deposit_share": deposit_share_str,
            "token": prompt.token,
            "expires_at": prompt.expires_at.isoformat(),
        }
        await coord._notify(
            text,
            event_key=f"reentry:{sa}:{ss}:{sp}:{trade_id}:g{prompt.generation}",
            account_id=account_id,
            kind="REENTRY_PROMPT",
            severity=NotificationSeverity.WARN,
            trade_ref=prompt.token,
            action="reentry_prompt",
            metadata=metadata,
        )
