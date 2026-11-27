"""Transport-neutral operator Re-Entry Prompt confirmation and skip use cases."""

from __future__ import annotations

from dataclasses import dataclass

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

REENTRY_TOKEN_MAX_BYTES = 32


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


__all__ = [
    "REENTRY_TOKEN_MAX_BYTES",
    "ReentryDecisionDTO",
    "ReentryMixin",
]
