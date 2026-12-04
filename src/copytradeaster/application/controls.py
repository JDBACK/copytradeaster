"""Follower control mutations: risk, notifications, pause, resume, and disconnect."""

from __future__ import annotations

from contextlib import suppress
from decimal import Decimal, InvalidOperation
from typing import Any

from copytradeaster.application import audit as _a
from copytradeaster.application import models as m
from copytradeaster.application.audit import (
    _control_audit_boundary,
    _is_false,
    _is_true,
    _maybe_await,
    _row_value,
    safe_boundary,
)
from copytradeaster.application.confirmations import ConfirmationsMixin
from copytradeaster.application.trade_views import risk_budget_steps

TESTNET_PERMISSION_FALLBACK_TTL_SECONDS = 86_400


def _is_first_validation_upgrade(before: str, after: str, signer: str) -> bool:
    bp, ap = before.rsplit(":", 2), after.rsplit(":", 2)
    return (
        len(bp) == 3
        and len(ap) == 3
        and bp[0] == ap[0]
        and bp[2] == ap[2]
        and bp[1] == "-"
        and bool(signer)
        and ap[1] == signer
    )


class ControlsMixin(ConfirmationsMixin):
    @safe_boundary("risk settings are unavailable")
    async def risk(self, user_id: int) -> m.RiskDTO:
        ctx, _, _ = await self._owned_account(user_id)
        return self._risk_dto(
            await self._call_required(self._settings, "get_policy", str(ctx.account_id))
        )

    @staticmethod
    def _decimal_input(value: Any) -> Decimal:
        if isinstance(value, (float, bool)) or value is None:
            raise m.ValidationError("risk values are invalid")
        try:
            res = Decimal(value)
        except (InvalidOperation, TypeError, ValueError):
            raise m.ValidationError("risk values are invalid") from None
        if not res.is_finite():
            raise m.ValidationError("risk values are invalid")
        return res

    @classmethod
    def _risk_dto(cls, policy: Any) -> m.RiskDTO:
        if policy in (_a._MISSING, None):
            raise m.ServiceUnavailableError("risk policy is unavailable")
        try:
            return m.RiskDTO(
                risk_percent=cls._decimal_input(_row_value(policy, "risk_percent")),
                risk_base=str(_row_value(policy, "risk_base", m.RISK_BASE)),
            )
        except _a._SAFE_ERRORS:
            raise
        except Exception:
            raise m.ValidationError("risk values are invalid") from None

    async def _previous_risk_percent(self, account_id: str) -> Decimal | None:
        try:
            pol = await self._call_required(self._settings, "get_policy", account_id)
            return self._decimal_input(_row_value(pol, "risk_percent"))
        except Exception:
            return None

    @_control_audit_boundary("update_risk")
    @safe_boundary("risk update is unavailable")
    async def update_risk(self, user_id: int, values: m.RiskUpdateInput) -> m.RiskDTO:
        ctx, _, _ = await self._owned_account(user_id)
        if not isinstance(values, m.RiskUpdateInput):
            raise m.ValidationError("risk values are invalid")
        if values.max_leverage is not None or values.max_entry_deviation_pct is not None:
            raise m.ValidationError("only risk_percent can be changed")
        val = self._decimal_input(values.risk_percent)
        if val < m.RISK_MIN or val > m.RISK_MAX or (val - m.RISK_MIN) % m.RISK_STEP != 0:
            raise m.ValidationError("risk values are invalid")
        aid = str(ctx.account_id)
        async with self._account_lock(aid):
            prev = await self._previous_risk_percent(aid)
            policy = await self._patch_policy(aid, risk_percent=val)
        facts = {"risk_percent": format(val, "f")}
        if prev is not None:
            facts["previous_percent"] = format(prev, "f")
        await self._record_system_event(aid, kind="RISK_CHANGED", facts=facts)
        return self._risk_dto(policy)

    @safe_boundary("risk preview is unavailable")
    async def risk_preview(self, user_id: int) -> m.RiskPreviewDTO:
        ctx, _, _ = await self._owned_account(user_id, allow_disabled=True)
        snap, ts = await self._snapshot(str(ctx.account_id), refresh=False)
        avail = self._available_usdt(snap)
        steps = (
            ()
            if avail is None
            else risk_budget_steps(
                avail, min_percent=m.RISK_MIN, max_percent=m.RISK_MAX, step=m.RISK_STEP
            )
        )
        return m.RiskPreviewDTO(avail, steps, ts, self._snapshot_freshness(snap, ts))

    @safe_boundary("notification settings are unavailable")
    async def notification_settings(self, user_id: int) -> m.NotificationSettingsDTO:
        ctx = await self._context(user_id)
        row = await self._user_row(ctx.user_id)
        s = await self._call_required(self._outbox, "counts_for_user", ctx.user_id)
        return m.NotificationSettingsDTO(
            bool(_row_value(row, "notifications_enabled", 1)),
            _a._as_datetime(_row_value(s, "last_sent_at")),
            int(_row_value(s, "PENDING", 0) or 0),
            int(_row_value(s, "FAILED", 0) or 0),
        )

    @_control_audit_boundary("set_notifications")
    @safe_boundary("notification setting is unavailable")
    async def set_notifications(self, user_id: int, enabled: bool) -> m.NotificationSettingsDTO:
        if not isinstance(enabled, bool):
            raise m.ValidationError("notification setting is invalid")
        ctx = await self._context(user_id)
        await self._call_required(self._users, "set_notifications_enabled", ctx.user_id, enabled)
        return await self.notification_settings(ctx.user_id)

    @_control_audit_boundary("pause")
    @safe_boundary("pause operation is unavailable")
    async def pause(self, user_id: int) -> m.DashboardDTO:
        await self._ensure_testnet()
        ctx, _, _ = await self._owned_account(user_id)
        aid = str(ctx.account_id)
        self._require_method(self._runtime, "pause_account")
        async with self._account_lock(aid):
            await self._patch_policy(aid, allow_new_entries=False)
            await self._rt("pause_account", aid)
        await self._record_system_event(aid, kind="COPY_PAUSED", facts={"allow_new_entries": False})
        return await self.dashboard(ctx.user_id)

    async def _master_requires_confirmation(self) -> bool:
        getter = getattr(self._runtime, "master_has_open_positions", _a._MISSING)
        if getter is _a._MISSING:
            raise m.ServiceUnavailableError("required application operation is unavailable")
        return bool(await _maybe_await(getter()) if callable(getter) else getter)

    async def _resume_context(self, account_id: str) -> m.ResumeContextDTO:
        try:
            in_pos: bool | None = await self._master_requires_confirmation()
        except Exception:
            in_pos = None
        snap, ts = await self._snapshot(account_id, refresh=False)
        return m.ResumeContextDTO(
            in_pos, self._snapshot_freshness(snap, ts), await self._cached_permission_ok(account_id)
        )

    async def _cached_permission_ok(self, account_id: str) -> bool | None:
        perm, _, row, exp_ms = await self._permission_state(account_id)
        if row is None or exp_ms is None:
            return None
        return bool(
            self._permission_triple_ok(perm, require_whitelist=True)
            and exp_ms > int(self._now().timestamp() * 1000)
            and perm.warning is None
        )

    async def _ensure_global_entries_allowed(self) -> None:
        if _is_true(await self._flag("emergency_active")):
            raise m.GlobalEmergencyActiveError("global emergency is active")
        if _is_false(await self._flag("allow_new_entries", "true")):
            raise m.GlobalPauseActiveError("global pause is active")

    async def _ensure_resume_permission(
        self, aid: str, val_ver: str, exp_ver: str | None
    ) -> tuple[str, str | None]:
        perm, checked_at, row, raw_exp = await self._permission_state(aid)
        had_before, exp_ms = row is not None, raw_exp or 0
        if self._permission_is_stale(checked_at, exp_ms):
            try:
                await self._refresh_permission_snapshot(aid)
            except m.ServiceUnavailableError:
                ov_ok = await self._override_allowed(aid, required=True)
                age = (
                    None
                    if checked_at is None
                    else max((self._now() - checked_at).total_seconds(), 0)
                )
                cache_ok = (
                    ov_ok
                    and age is not None
                    and age <= TESTNET_PERMISSION_FALLBACK_TTL_SECONDS
                    and exp_ms > int(self._now().timestamp() * 1000)
                    and self._permission_triple_ok(perm, require_whitelist=True)
                    and perm.warning == "permission_check_override"
                )
                if not cache_ok:
                    raise
                _a.log.warning(
                    "signed Agent permission refresh unavailable; using bounded Testnet "
                    "override cache account_id=%s age_s=%d",
                    aid,
                    int(age),
                )
            else:
                perm, checked_at, row, raw_exp = await self._permission_state(aid)
                if self._permission_is_stale(checked_at, raw_exp or 0):
                    raise m.StaleOperationError("permission validation is stale")
                if not had_before and row is not None:
                    refreshed = await self._account_version(aid)
                    signer = str(_row_value(row, "signer_address", "") or "")
                    if _is_first_validation_upgrade(val_ver, refreshed, signer):
                        if exp_ver == val_ver:
                            exp_ver = refreshed
                        val_ver = refreshed
        ov_ok = (
            await self._override_allowed(aid, required=True)
            if perm.warning == "permission_check_override"
            else False
        )
        if not self._permission_triple_ok(perm, require_whitelist=True) or (
            perm.warning is not None and not (perm.warning == "permission_check_override" and ov_ok)
        ):
            raise m.StaleOperationError("permission validation is not sufficient")
        return val_ver, exp_ver

    async def _resume_account(
        self, user_id: int, account_id: str, *, expected_account_version: str | None = None
    ) -> m.DashboardDTO:
        await self._ensure_testnet()
        await self._ensure_ready()
        ctx, row, _ = await self._owned_account(user_id, account_id)
        if (st := await self._system_state()) is not m.SystemState.READY:
            raise m.StaleOperationError(f"system state is not ready for resume (state={st.value})")
        if not _is_true(_row_value(row, "enabled", 0)):
            raise m.AuthorizationError("account is disconnected")
        await self._ensure_global_entries_allowed()
        if not await self._runtime_registered(account_id):
            raise m.ServiceUnavailableError("account runtime is unavailable")
        val_ver = await self._account_version(account_id)
        if expected_account_version is not None and val_ver != expected_account_version:
            raise m.ConfirmationExpiredError("confirmation account has changed")
        val_ver, expected_account_version = await self._ensure_resume_permission(
            account_id, val_ver, expected_account_version
        )
        snap, _ = await self._snapshot(account_id, refresh=True)
        await self._rt("validate_resume_safety", account_id, snap)
        self._require_method(self._runtime, "resume_account")
        async with self._global_mutation_lock, self._account_lock(account_id):
            await self._ensure_global_entries_allowed()
            _, lrow, _ = await self._owned_account(user_id, account_id)
            if not _is_true(_row_value(lrow, "enabled", 0)):
                raise m.StaleOperationError("account changed during resume")
            if not await self._runtime_registered(account_id):
                raise m.StaleOperationError("account runtime changed during resume")
            if await self._account_version(account_id) != val_ver:
                raise m.StaleOperationError("account credentials changed during resume")
            if expected_account_version is not None and val_ver != expected_account_version:
                raise m.ConfirmationExpiredError("confirmation account has changed")
            await self._patch_policy(account_id, enabled=True, allow_new_entries=True)
            try:
                await self._rt("resume_account", account_id)
                await self._rt("reconcile_account", account_id)
            except Exception:
                with suppress(Exception):
                    await self._patch_policy(account_id, allow_new_entries=False)
                raise
        return await self.dashboard(ctx.user_id)

    @_control_audit_boundary("resume")
    @safe_boundary("resume operation is unavailable")
    async def resume(
        self, user_id: int, confirmation: m.Confirmation | None = None
    ) -> m.DashboardDTO:
        ctx, _, _ = await self._owned_account(user_id)
        if confirmation is None:
            raise m.ConfirmationExpiredError("resume confirmation is required")
        rec = await self._consume_confirmation(
            ctx.user_id, confirmation, expected=m.ConfirmationAction.RESUME
        )
        aid = str(ctx.account_id)
        dash = await self._resume_account(
            ctx.user_id, aid, expected_account_version=rec.account_version
        )
        await self._record_system_event(aid, kind="COPY_RESUMED", facts={"allow_new_entries": True})
        return dash

    async def _perform_disconnect(
        self, user_id: int, account_id: str, *, expected_account_version: str
    ) -> m.DashboardDTO:
        await self._ensure_testnet()
        ctx, _, _ = await self._owned_account(user_id, account_id)
        lc_factory = self._require_method(self._runtime, "follower_lifecycle")
        commit_dc = self._require_method(self._runtime, "commit_disconnect")
        async with self._account_lock(account_id), lc_factory(account_id) as lc:
            if await self._account_version(account_id) != expected_account_version:
                raise m.ConfirmationExpiredError("confirmation account has changed")
            self._require_method(lc, "assert_safe_to_remove")
            self._require_method(lc, "unpublish_after_commit")
            await self._patch_policy(account_id, allow_new_entries=False)
            await self._call_required(lc, "assert_safe_to_remove")
            if await _maybe_await(commit_dc(account_id)) is False:
                raise m.ServiceUnavailableError("disconnect commit was not completed")
            await self._call_required(lc, "unpublish_after_commit")
        if callable(cancel := getattr(self._outbox, "cancel_pending_for_account", None)):
            await _maybe_await(cancel(account_id))
        await self._notify_account_disconnected(account_id)
        return await self.dashboard(ctx.user_id)
