"""Single-use bounded confirmation token store and confirmed action dispatch."""

from __future__ import annotations

import secrets
from datetime import timedelta
from typing import Any

from copytradeaster.application import audit as _a
from copytradeaster.application import models as m
from copytradeaster.application.audit import _control_audit_boundary, safe_boundary

CONFIRMATION_TOKEN_MAX_BYTES = 16
_CA = m.ConfirmationAction
_GLOBAL_HANDLERS: dict[m.ConfirmationAction, str] = {
    _CA.GLOBAL_PAUSE: "_perform_global_pause",
    _CA.GLOBAL_RESUME: "_perform_global_resume",
    _CA.GLOBAL_EMERGENCY: "_perform_global_emergency",
}


def _valid_token(token: Any) -> bool:
    return (
        isinstance(token, str)
        and bool(token)
        and token.isascii()
        and len(token.encode("utf-8")) <= CONFIRMATION_TOKEN_MAX_BYTES
    )


def _new_token() -> str:
    token = secrets.token_urlsafe(12)
    if not _valid_token(token):
        raise m.ServiceUnavailableError("confirmation token budget exceeded")
    return token


class ConfirmationsMixin:
    @safe_boundary("confirmation is unavailable")
    async def begin_confirmation(
        self, user_id: int, action: m.ConfirmationAction, account_id: str | None = None
    ) -> m.Confirmation:
        try:
            norm = _CA(action)
        except ValueError:
            raise m.ValidationError("confirmation action is invalid") from None
        if norm is _CA.EMERGENCY:
            raise m.AuthorizationError("follower emergency is admin-only")
        if norm in _GLOBAL_HANDLERS:
            ctx = await self._context(user_id, admin=True)
            if account_id is not None:
                raise m.ValidationError("global confirmation cannot bind an account")
            bound = None
        else:
            ctx, _, _ = await self._owned_account(user_id, account_id)
            bound = str(ctx.account_id)
        ver = None if bound is None else await self._account_version(bound)
        rctx = (
            await self._resume_context(bound) if norm is _CA.RESUME and bound is not None else None
        )
        now = self._now()
        expires = now + timedelta(seconds=self._confirmation_ttl)
        token = _new_token()
        rec = _a._ConfirmationRecord(ctx.user_id, norm, bound, ver, expires)
        async with self._confirmation_lock:
            for k in [k for k, v in self._confirmations.items() if v.expires_at <= now]:
                self._confirmations.pop(k, None)
            ukeys = [k for k, v in self._confirmations.items() if v.user_id == ctx.user_id]
            while len(ukeys) >= _a.MAX_CONFIRMATIONS_PER_USER:
                self._confirmations.pop(ukeys.pop(0), None)
            if len(self._confirmations) >= _a.MAX_CONFIRMATIONS_GLOBAL:
                raise m.ServiceUnavailableError("confirmation store is temporarily full")
            self._confirmations[token] = rec
        return m.Confirmation(token, norm, bound, expires, rctx)

    async def _consume_confirmation(
        self, user_id: int, conf: m.Confirmation, *, expected: m.ConfirmationAction
    ) -> _a._ConfirmationRecord:
        cid = self._numeric_id(user_id)
        if cid is None or not isinstance(conf, m.Confirmation) or not _valid_token(conf.token):
            raise m.ConfirmationExpiredError("confirmation is invalid or expired")
        try:
            action = _CA(conf.action)
        except ValueError:
            raise m.ConfirmationExpiredError("confirmation is invalid or expired") from None
        if action is not expected:
            raise m.AuthorizationError("confirmation action is not authorized")
        now = self._now()
        async with self._confirmation_lock:
            rec = self._confirmations.get(conf.token)
            if rec is None or rec.expires_at <= now or rec.user_id != cid:
                if rec is not None and rec.expires_at <= now:
                    self._confirmations.pop(conf.token, None)
                raise m.ConfirmationExpiredError("confirmation is invalid or expired")
            if rec.action is not action or rec.account_id != conf.account_id:
                raise m.AuthorizationError("confirmation scope is not authorized")
            self._confirmations.pop(conf.token, None)
        if rec.account_id is not None:
            try:
                cur_ver = await self._account_version(rec.account_id)
            except m.ServiceUnavailableError:
                raise m.ConfirmationExpiredError(
                    "confirmation account version is unavailable"
                ) from None
            if cur_ver != rec.account_version:
                raise m.ConfirmationExpiredError("confirmation account has changed")
        return rec

    @_control_audit_boundary("confirm_action")
    @safe_boundary("confirmed operation is unavailable")
    async def confirm_action(self, user_id: int, confirmation: m.Confirmation) -> m.DashboardDTO:
        if not isinstance(confirmation, m.Confirmation):
            raise m.ConfirmationExpiredError("confirmation is invalid or expired")
        try:
            action = _CA(confirmation.action)
        except (ValueError, TypeError):
            raise m.ConfirmationExpiredError("confirmation is invalid or expired") from None
        if action is _CA.EMERGENCY:
            raise m.AuthorizationError("follower emergency is admin-only")
        if action in (_CA.RESUME, _CA.DISCONNECT):
            ctx, _, _ = await self._owned_account(user_id, confirmation.account_id)
            rec = await self._consume_confirmation(user_id, confirmation, expected=action)
            aid = str(ctx.account_id)
            if action is _CA.RESUME:
                return await self._resume_account(
                    ctx.user_id, aid, expected_account_version=rec.account_version
                )
            if rec.account_version is None:
                raise m.ConfirmationExpiredError("confirmation account version is unavailable")
            return await self._perform_disconnect(
                ctx.user_id, aid, expected_account_version=rec.account_version
            )
        if (handler := _GLOBAL_HANDLERS.get(action)) is None:
            raise m.ValidationError("confirmation action is invalid")
        ctx = await self._context(user_id, admin=True)
        await self._consume_confirmation(user_id, confirmation, expected=action)
        await getattr(self, handler)()
        return await self.dashboard(ctx.user_id)
