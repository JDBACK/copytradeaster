"""Transport-neutral operator Re-Entry Prompt confirmation and skip use cases."""

from __future__ import annotations

from dataclasses import dataclass
from decimal import Decimal, InvalidOperation

from copytradeaster.application.audit import (
    _SAFE_ERRORS,
    _control_audit_boundary,
    _is_false,
    _is_true,
)
from copytradeaster.application.models import (
    AuthorizationError,
    ConfirmationExpiredError,
    GlobalEmergencyActiveError,
    GlobalPauseActiveError,
    ServiceUnavailableError,
    StaleOperationError,
)
from copytradeaster.domain.models import PositionKey, PosSide, format_money
from copytradeaster.trading.target_builder import resolve_deposit_share, stop_usable

REENTRY_TOKEN_MAX_BYTES = 32


@dataclass(frozen=True, slots=True)
class ReentryCandidateDTO:
    """Active protective-blocked episode eligible for on-demand operator re-entry."""

    token: str
    account_id: str
    symbol: str
    pos_side: str
    trade_id: int
    generation: int
    cause: str
    leader_entry: str | None
    leader_sl: str | None
    leader_tp: str | None
    deposit_share: str | None
    sl_valid: bool


@dataclass(frozen=True, slots=True)
class ReentryDecisionDTO:
    """Typed outcome of an operator Re-Entry Prompt confirm or skip decision."""

    decision: str
    account_id: str
    symbol: str
    pos_side: str
    trade_id: int
    cause: str
    token: str


def _valid_reentry_token(token: object) -> str | None:
    if not isinstance(token, str):
        return None
    raw = token.strip()
    if (
        not raw
        or not raw.isascii()
        or ":" in raw
        or any(ch.isspace() for ch in raw)
        or len(raw.encode("utf-8")) > REENTRY_TOKEN_MAX_BYTES
    ):
        return None
    return raw


class ReentryMixin:
    """Operator confirmation/skip handlers for ADR 0004 Re-Entry Prompts."""

    @_control_audit_boundary("confirm_reentry")
    async def confirm_reentry(self, user_id: int, token: str) -> ReentryDecisionDTO:
        """Verify ownership, atomically consume token, clear episode latch, and reconcile."""
        try:
            clean_token = _valid_reentry_token(token)
            if clean_token is None:
                raise ConfirmationExpiredError("re-entry confirmation is invalid or expired")
            if self._reentry_prompts is None or self._basis is None or self._trades is None:
                raise ServiceUnavailableError("re-entry storage is unavailable")

            prompt = await self._reentry_prompts.get(clean_token)
            if prompt is None:
                raise ConfirmationExpiredError("re-entry confirmation is invalid or expired")

            context, _, _ = await self._owned_account(user_id, prompt.account_id)
            if prompt.telegram_user_id is not None and prompt.telegram_user_id != context.user_id:
                raise AuthorizationError("re-entry prompt belongs to another user")

            self._require_method(self._runtime, "reconcile_account")
            account_id = str(context.account_id)

            async with self._account_lock(account_id):
                fresh = await self._reentry_prompts.get(clean_token)
                if fresh is None or fresh.status != "PENDING":
                    raise ConfirmationExpiredError("re-entry confirmation is invalid or expired")
                now = self._now()
                if fresh.expires_at <= now:
                    await self._reentry_prompts.mark_expired(clean_token, now=now)
                    raise ConfirmationExpiredError("re-entry confirmation has expired")

                if _is_true(await self._flag("emergency_active")):
                    raise GlobalEmergencyActiveError("global emergency is active")
                if _is_false(await self._flag("allow_new_entries", "true")):
                    raise GlobalPauseActiveError("global pause is active")

                policy = await self._call_required(self._settings, "get_policy", account_id)
                if policy is None or not policy.enabled or not policy.allow_new_entries:
                    raise StaleOperationError("account copy trading is paused")

                if getattr(self._runtime, "ready", True) is False:
                    raise ServiceUnavailableError("runtime is not ready for re-entry")
                entry_admitted = await self._call_optional(self._runtime, "is_entry_admitted")
                if entry_admitted is False:
                    raise ServiceUnavailableError("master signal feed is stale or offline")

                active = await self._trades.active_trade(fresh.symbol, fresh.pos_side)
                if active is None or int(active["trade_id"]) != fresh.trade_id:
                    await self._reentry_prompts.mark_expired(clean_token, now=now)
                    raise StaleOperationError("leader position episode is no longer active")

                still_open = await self._call_optional(
                    self._runtime, "is_master_position_open", fresh.symbol, fresh.pos_side
                )
                if still_open is False:
                    await self._reentry_prompts.mark_expired(clean_token, now=now)
                    raise StaleOperationError("leader position is already closed")

                consumed = await self._reentry_prompts.consume(
                    clean_token,
                    user_id=context.user_id,
                    new_status="CONFIRMED",
                    now=now,
                )
                if consumed is None:
                    raise ConfirmationExpiredError("re-entry confirmation is invalid or expired")

                cleared = await self._basis.clear_episode_reentry_block(
                    account_id,
                    consumed.symbol,
                    consumed.pos_side,
                    consumed.trade_id,
                )
                if not cleared:
                    raise StaleOperationError("episode block is no longer active for this trade")

                await self._call_required(self._runtime, "reconcile_account", account_id)

            return ReentryDecisionDTO(
                decision="confirmed",
                account_id=account_id,
                symbol=consumed.symbol,
                pos_side=consumed.pos_side,
                trade_id=consumed.trade_id,
                cause=consumed.cause,
                token=consumed.token,
            )
        except _SAFE_ERRORS:
            raise
        except Exception:
            raise ServiceUnavailableError("re-entry confirmation is unavailable") from None

    @_control_audit_boundary("skip_reentry")
    async def skip_reentry(self, user_id: int, token: str) -> ReentryDecisionDTO:
        """Consume a single-use Re-Entry Prompt token while keeping the episode latch intact."""
        try:
            clean_token = _valid_reentry_token(token)
            if clean_token is None:
                raise ConfirmationExpiredError("re-entry confirmation is invalid or expired")
            if self._reentry_prompts is None:
                raise ServiceUnavailableError("re-entry storage is unavailable")

            prompt = await self._reentry_prompts.get(clean_token)
            if prompt is None:
                raise ConfirmationExpiredError("re-entry confirmation is invalid or expired")

            context, _, _ = await self._owned_account(user_id, prompt.account_id)
            if prompt.telegram_user_id is not None and prompt.telegram_user_id != context.user_id:
                raise AuthorizationError("re-entry prompt belongs to another user")

            account_id = str(context.account_id)
            async with self._account_lock(account_id):
                fresh = await self._reentry_prompts.get(clean_token)
                if fresh is None or fresh.status != "PENDING":
                    raise ConfirmationExpiredError("re-entry confirmation is invalid or expired")
                now = self._now()
                if fresh.expires_at <= now:
                    await self._reentry_prompts.mark_expired(clean_token, now=now)
                    raise ConfirmationExpiredError("re-entry confirmation has expired")

                consumed = await self._reentry_prompts.consume(
                    clean_token,
                    user_id=context.user_id,
                    new_status="SKIPPED",
                    now=now,
                )
                if consumed is None:
                    raise ConfirmationExpiredError("re-entry confirmation is invalid or expired")

            return ReentryDecisionDTO(
                decision="skipped",
                account_id=account_id,
                symbol=consumed.symbol,
                pos_side=consumed.pos_side,
                trade_id=consumed.trade_id,
                cause=consumed.cause,
                token=consumed.token,
            )
        except _SAFE_ERRORS:
            raise
        except Exception:
            raise ServiceUnavailableError("re-entry skip is unavailable") from None

    @_control_audit_boundary("list_reentry_prompts")
    async def list_reentry_prompts(self, user_id: int) -> list[ReentryCandidateDTO]:
        """List protective-blocked active leader episodes and mint fresh operator tokens."""
        try:
            if self._reentry_prompts is None or self._basis is None or self._trades is None:
                raise ServiceUnavailableError("re-entry storage is unavailable")

            context, _, _ = await self._owned_account(user_id)
            account_id = str(context.account_id)
            master = await self._call_optional(self._runtime, "current_master_state")
            if master is None or not hasattr(master, "positions"):
                return []

            blocked_rows = await self._basis.list_own_protective_blocked(account_id)
            if not blocked_rows:
                return []

            ttl_seconds = int(
                getattr(
                    getattr(self._runtime, "cfg", None),
                    "reentry_prompt_ttl_s",
                    self._reentry_prompts.DEFAULT_TTL_SECONDS,
                )
                or self._reentry_prompts.DEFAULT_TTL_SECONDS
            )
            now = self._now()
            candidates: list[ReentryCandidateDTO] = []
            async with self._account_lock(account_id):
                for row in blocked_rows:
                    symbol = str(row["symbol"]).strip().upper()
                    pos_side = str(row["pos_side"]).strip().upper()
                    trade_id = int(row["episode_trade_id"])
                    try:
                        last_qty = Decimal(str(row["last_observed_qty"] or "0"))
                    except (InvalidOperation, TypeError, ValueError):
                        last_qty = Decimal(0)
                    if last_qty != 0:
                        continue

                    active = await self._trades.active_trade(symbol, pos_side)
                    if active is None or int(active["trade_id"]) != trade_id:
                        continue

                    try:
                        key = PositionKey(symbol, PosSide(pos_side))
                    except ValueError:
                        continue
                    master_pos = master.positions.get(key)
                    if master_pos is None or master_pos.qty == 0:
                        continue

                    raw_mark = await self._call_optional(
                        self._runtime, "follower_mark_price", account_id, symbol
                    )
                    venue_mark = raw_mark if isinstance(raw_mark, Decimal) else None
                    sl_valid = (
                        True
                        if master_pos.stop is None
                        else stop_usable(
                            master_pos,
                            master_pos.stop.stop_price,
                            venue_mark_price=venue_mark,
                        )
                    )
                    cause = str(row["own_protective_cause"] or "SL").strip().upper() or "SL"
                    min_gen = int(row["reentry_generation"] or 0)
                    leader_entry = (
                        format_money(master_pos.entry_price) if master_pos.entry_price > 0 else None
                    )
                    leader_sl = (
                        format_money(master_pos.stop.stop_price)
                        if master_pos.stop is not None
                        else None
                    )
                    leader_tp = (
                        format_money(master_pos.take_profit.stop_price)
                        if master_pos.take_profit is not None
                        else None
                    )
                    share = resolve_deposit_share(master, master_pos)
                    deposit_share_str = format_money(share) if share is not None else None

                    prompt, _ = await self._reentry_prompts.create_refresh_prompt(
                        account_id=account_id,
                        symbol=symbol,
                        pos_side=pos_side,
                        trade_id=trade_id,
                        min_generation=min_gen,
                        cause=cause,
                        ttl_seconds=ttl_seconds,
                        telegram_user_id=context.user_id,
                        leader_entry=leader_entry,
                        leader_sl=leader_sl,
                        leader_tp=leader_tp,
                        deposit_share=deposit_share_str,
                        allow_after_skip=True,
                        reuse_pending_if_unchanged=True,
                        now=now,
                    )
                    candidates.append(
                        ReentryCandidateDTO(
                            token=prompt.token,
                            account_id=account_id,
                            symbol=symbol,
                            pos_side=pos_side,
                            trade_id=trade_id,
                            generation=prompt.generation,
                            cause=cause,
                            leader_entry=leader_entry,
                            leader_sl=leader_sl,
                            leader_tp=leader_tp,
                            deposit_share=deposit_share_str,
                            sl_valid=sl_valid,
                        )
                    )
            return candidates
        except _SAFE_ERRORS:
            raise
        except Exception:
            raise ServiceUnavailableError("re-entry list is unavailable") from None


__all__ = [
    "REENTRY_TOKEN_MAX_BYTES",
    "ReentryCandidateDTO",
    "ReentryDecisionDTO",
    "ReentryMixin",
]
