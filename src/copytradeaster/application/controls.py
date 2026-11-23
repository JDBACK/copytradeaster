"""Follower control mutations: risk, notifications, pause, resume, disconnect, confirmations."""

from __future__ import annotations

from contextlib import suppress
from datetime import timedelta
from decimal import Decimal, InvalidOperation
from typing import Any

from copytradeaster.application.audit import (
    _MISSING,
    _SAFE_ERRORS,
    CONFIRMATION_TOKEN_MAX_BYTES,
    MAX_CONFIRMATIONS_GLOBAL,
    MAX_CONFIRMATIONS_PER_USER,
    TESTNET_PERMISSION_FALLBACK_TTL_SECONDS,
    _as_datetime,
    _ConfirmationRecord,
    _control_audit_boundary,
    _is_false,
    _is_true,
    _maybe_await,
    _new_confirmation_token,
    _row_value,
    log,
)
from copytradeaster.application.models import (
    RISK_BASE,
    RISK_MAX,
    RISK_MIN,
    RISK_PRESETS,
    RISK_STEP,
    AuthorizationError,
    Confirmation,
    ConfirmationAction,
    ConfirmationExpiredError,
    DashboardDTO,
    GlobalEmergencyActiveError,
    GlobalPauseActiveError,
    NotificationSettingsDTO,
    ResumeContextDTO,
    RiskDTO,
    RiskPreviewDTO,
    RiskUpdateInput,
    ServiceUnavailableError,
    SnapshotFreshness,
    StaleOperationError,
    SystemState,
    ValidationError,
)
from copytradeaster.application.trade_views import risk_budget_steps


class ControlsMixin:
    """Follower risk, notifications, pause/resume, disconnect, and confirmation store."""

    async def risk(self, user_id: int) -> RiskDTO:
        try:
            context, _, _ = await self._owned_account(user_id)
            policy = await self._call_required(
                self._settings, "get_policy", str(context.account_id)
            )
            return self._risk_dto(policy)
        except _SAFE_ERRORS:
            raise
        except Exception:
            raise ServiceUnavailableError("risk settings are unavailable") from None

    @staticmethod
    def _decimal_input(value: Any, field: str) -> Decimal:
        if isinstance(value, (float, bool)) or value is None:
            raise ValidationError("risk values are invalid")
        try:
            result = Decimal(value)
        except (InvalidOperation, TypeError, ValueError):
            raise ValidationError("risk values are invalid") from None
        if not result.is_finite():
            raise ValidationError("risk values are invalid")
        del field
        return result

    @classmethod
    def _risk_dto(cls, policy: Any) -> RiskDTO:
        if policy is None or policy is _MISSING:
            raise ServiceUnavailableError("risk policy is unavailable")
        try:
            risk = cls._decimal_input(_row_value(policy, "risk_percent"), "risk_percent")
            return RiskDTO(
                risk_percent=risk,
                min=RISK_MIN,
                max=RISK_MAX,
                step=RISK_STEP,
                presets=RISK_PRESETS,
                risk_base=str(_row_value(policy, "risk_base", RISK_BASE)),
            )
        except _SAFE_ERRORS:
            raise
        except Exception:
            raise ValidationError("risk values are invalid") from None

    async def _previous_risk_percent(self, account_id: str) -> Decimal | None:
        """Last saved risk percent for feed facts; None when unreadable."""
        try:
            policy = await self._call_required(self._settings, "get_policy", account_id)
            return self._decimal_input(_row_value(policy, "risk_percent"), "risk_percent")
        except Exception:  # noqa: BLE001 - advisory fact only
            return None

    @_control_audit_boundary("update_risk")
    async def update_risk(self, user_id: int, values: RiskUpdateInput) -> RiskDTO:
        try:
            context, _, _ = await self._owned_account(user_id)
            if not isinstance(values, RiskUpdateInput):
                raise ValidationError("risk values are invalid")
            if values.max_leverage is not None or values.max_entry_deviation_pct is not None:
                raise ValidationError("only risk_percent can be changed")
            if values.risk_percent is None:
                raise ValidationError("risk values are invalid")
            value = self._decimal_input(values.risk_percent, "risk_percent")
            if value < RISK_MIN or value > RISK_MAX:
                raise ValidationError("risk values are invalid")
            if (value - RISK_MIN) % RISK_STEP != 0:
                raise ValidationError("risk values are invalid")
            changes: dict[str, Any] = {"risk_percent": value}
            account_id = str(context.account_id)
            async with self._account_lock(account_id):
                previous = await self._previous_risk_percent(account_id)
                policy = await self._call_required(
                    self._settings, "patch_policy", account_id, **changes
                )
            facts: dict[str, str] = {"risk_percent": format(value, "f")}
            if previous is not None:
                facts["previous_percent"] = format(previous, "f")
            await self._record_system_event(account_id, kind="RISK_CHANGED", facts=facts)
            return self._risk_dto(policy)
        except _SAFE_ERRORS:
            raise
        except Exception:
            raise ServiceUnavailableError("risk update is unavailable") from None

    async def risk_preview(self, user_id: int) -> RiskPreviewDTO:
        """Money examples for every allowed risk step over the cached snapshot."""
        try:
            context, _, _ = await self._owned_account(user_id, allow_disabled=True)
            account_id = str(context.account_id)
            snapshot, captured_at = await self._snapshot(account_id, refresh=False)
            available = self._available_usdt(snapshot)
            if snapshot is None or captured_at is None:
                freshness = SnapshotFreshness.UNAVAILABLE
            elif (self._now() - captured_at).total_seconds() > self._snapshot_ttl_seconds():
                freshness = SnapshotFreshness.STALE
            else:
                freshness = SnapshotFreshness.FRESH
            if available is None:
                return RiskPreviewDTO(None, (), captured_at, freshness)
            steps = risk_budget_steps(
                available,
                min_percent=RISK_MIN,
                max_percent=RISK_MAX,
                step=RISK_STEP,
            )
            return RiskPreviewDTO(available, steps, captured_at, freshness)
        except _SAFE_ERRORS:
            raise
        except Exception:
            raise ServiceUnavailableError("risk preview is unavailable") from None

    async def notification_settings(self, user_id: int) -> NotificationSettingsDTO:
        try:
            context = await self._context(user_id)
            row = await self._user_row(context.user_id)
            summary = await self._call_required(self._outbox, "counts_for_user", context.user_id)
            return NotificationSettingsDTO(
                enabled=bool(_row_value(row, "notifications_enabled", 1)),
                last_delivery_at=_as_datetime(_row_value(summary, "last_sent_at")),
                pending=int(_row_value(summary, "PENDING", 0) or 0),
                failed=int(_row_value(summary, "FAILED", 0) or 0),
            )
        except _SAFE_ERRORS:
            raise
        except Exception:
            raise ServiceUnavailableError("notification settings are unavailable") from None

    @_control_audit_boundary("set_notifications")
    async def set_notifications(self, user_id: int, enabled: bool) -> NotificationSettingsDTO:
        try:
            if isinstance(enabled, bool) is False:
                raise ValidationError("notification setting is invalid")
            context = await self._context(user_id)
            await self._call_required(
                self._users, "set_notifications_enabled", context.user_id, enabled
            )
            return await self.notification_settings(context.user_id)
        except _SAFE_ERRORS:
            raise
        except Exception:
            raise ServiceUnavailableError("notification setting is unavailable") from None

    @_control_audit_boundary("pause")
    async def pause(self, user_id: int) -> DashboardDTO:
        try:
            await self._ensure_testnet()
            context, _, _ = await self._owned_account(user_id)
            account_id = str(context.account_id)
            self._require_method(self._runtime, "pause_account")
            async with self._account_lock(account_id):
                await self._call_required(
                    self._settings,
                    "patch_policy",
                    account_id,
                    allow_new_entries=False,
                )
                await self._call_required(self._runtime, "pause_account", account_id)
            await self._record_system_event(
                account_id, kind="COPY_PAUSED", facts={"allow_new_entries": False}
            )
            return await self.dashboard(context.user_id)
        except _SAFE_ERRORS:
            raise
        except Exception:
            raise ServiceUnavailableError("pause operation is unavailable") from None

    async def _master_requires_confirmation(self) -> bool:
        getter = getattr(self._runtime, "master_has_open_positions", _MISSING)
        if getter is _MISSING:
            raise ServiceUnavailableError("required application operation is unavailable")
        if callable(getter):
            result = await _maybe_await(getter())
        else:
            result = getter
        return bool(result)

    async def _resume_context(self, account_id: str) -> ResumeContextDTO:
        """Cached-only resume facts for the confirmation copy."""
        try:
            master_in_position: bool | None = await self._master_requires_confirmation()
        except Exception:
            master_in_position = None
        snapshot, captured_at = await self._snapshot(account_id, refresh=False)
        if snapshot is None or captured_at is None:
            snapshot_freshness = SnapshotFreshness.UNAVAILABLE
        elif (self._now() - captured_at).total_seconds() > self._snapshot_ttl_seconds():
            snapshot_freshness = SnapshotFreshness.STALE
        else:
            snapshot_freshness = SnapshotFreshness.FRESH
        permission_ok = await self._cached_permission_ok(account_id)
        return ResumeContextDTO(master_in_position, snapshot_freshness, permission_ok)

    async def _cached_permission_ok(self, account_id: str) -> bool | None:
        """Verified-only cached proof; None when no proof exists either way."""
        row = await self._validation_row(account_id)
        if row is None:
            return None
        permission, _ = await self._permission(account_id)
        triple_ok = (
            permission.can_read is True
            and permission.can_perp_trade is True
            and permission.can_withdraw is False
            and permission.whitelist_ok is True
        )
        try:
            expiry_ms = int(_row_value(row, "expired_ms", 0))
        except (TypeError, ValueError):
            return None
        now_ms = int(self._now().timestamp() * 1000)
        warning_ok = permission.warning is None
        return bool(triple_ok and expiry_ms > now_ms and warning_ok)

    async def _resume_account(
        self,
        user_id: int,
        account_id: str,
        *,
        expected_account_version: str | None = None,
    ) -> DashboardDTO:
        await self._ensure_testnet()
        await self._ensure_ready()
        context, row, _ = await self._owned_account(user_id, account_id)
        system_state = await self._system_state()
        if system_state is not SystemState.READY:
            raise StaleOperationError(
                f"system state is not ready for resume (state={system_state.value})"
            )
        if not _is_true(_row_value(row, "enabled", 0)):
            raise AuthorizationError("account is disconnected")
        if _is_true(await self._flag("emergency_active")):
            raise GlobalEmergencyActiveError("global emergency is active")
        if _is_false(await self._flag("allow_new_entries", "true")):
            raise GlobalPauseActiveError("global pause is active")
        if not await self._runtime_registered(account_id):
            raise ServiceUnavailableError("account runtime is unavailable")
        validated_account_version = await self._account_version(account_id)
        if (
            expected_account_version is not None
            and validated_account_version != expected_account_version
        ):
            raise ConfirmationExpiredError("confirmation account has changed")
        permission, checked_at = await self._permission(account_id)
        validation_row = await self._validation_row(account_id)
        had_validation_before = validation_row is not None
        try:
            permission_expiry = int(_row_value(validation_row, "expired_ms", 0))
        except (TypeError, ValueError):
            permission_expiry = 0
        permission_stale = (
            checked_at is None
            or (self._now() - checked_at).total_seconds() > self._permission_ttl
            or permission_expiry <= int(self._now().timestamp() * 1000)
        )
        if permission_stale:
            try:
                await self._refresh_permission_snapshot(account_id)
            except ServiceUnavailableError:
                override_method = self._require_method(self._runtime, "permission_override_allowed")
                override_allowed = bool(await _maybe_await(override_method(account_id)))
                age_seconds = (
                    None
                    if checked_at is None
                    else max((self._now() - checked_at).total_seconds(), 0)
                )
                cached_override_valid = (
                    override_allowed
                    and age_seconds is not None
                    and age_seconds <= TESTNET_PERMISSION_FALLBACK_TTL_SECONDS
                    and permission_expiry > int(self._now().timestamp() * 1000)
                    and permission.can_read is True
                    and permission.can_perp_trade is True
                    and permission.can_withdraw is False
                    and permission.whitelist_ok is True
                    and permission.warning == "permission_check_override"
                )
                if not cached_override_valid:
                    raise
                log.warning(
                    "signed Agent permission refresh unavailable; using bounded Testnet "
                    "override cache account_id=%s age_s=%d",
                    account_id,
                    int(age_seconds),
                )
            else:
                permission, checked_at = await self._permission(account_id)
                validation_row = await self._validation_row(account_id)
                try:
                    permission_expiry = int(_row_value(validation_row, "expired_ms", 0))
                except (TypeError, ValueError):
                    permission_expiry = 0
                if (
                    checked_at is None
                    or (self._now() - checked_at).total_seconds() > self._permission_ttl
                    or permission_expiry <= int(self._now().timestamp() * 1000)
                ):
                    raise StaleOperationError("permission validation is stale")
                # First resume after CLI/direct import may start with no agent_validations row:
                # only the signer slot transitions from '-' to the freshly validated signer while
                # credential updated_at and account enabled remain unchanged.
                if not had_validation_before and validation_row is not None:
                    refreshed_version = await self._account_version(account_id)
                    before_parts = validated_account_version.rsplit(":", 2)
                    after_parts = refreshed_version.rsplit(":", 2)
                    refreshed_signer = str(_row_value(validation_row, "signer_address", "") or "")
                    if (
                        len(before_parts) == 3
                        and len(after_parts) == 3
                        and before_parts[0] == after_parts[0]
                        and before_parts[2] == after_parts[2]
                        and before_parts[1] == "-"
                        and refreshed_signer
                        and after_parts[1] == refreshed_signer
                    ):
                        if expected_account_version == validated_account_version:
                            expected_account_version = refreshed_version
                        validated_account_version = refreshed_version
        override_allowed = False
        if permission.warning == "permission_check_override":
            override_method = self._require_method(self._runtime, "permission_override_allowed")
            override_allowed = bool(await _maybe_await(override_method(account_id)))
        if (
            permission.can_read is not True
            or permission.can_perp_trade is not True
            or permission.can_withdraw is not False
            or (
                permission.warning is not None
                and not (permission.warning == "permission_check_override" and override_allowed)
            )
            or permission.whitelist_ok is not True
        ):
            raise StaleOperationError("permission validation is not sufficient")
        snapshot, _ = await self._snapshot(account_id, refresh=True)
        await self._call_required(self._runtime, "validate_resume_safety", account_id, snapshot)
        self._require_method(self._runtime, "resume_account")
        async with self._global_mutation_lock, self._account_lock(account_id):
            if _is_true(await self._flag("emergency_active")):
                raise GlobalEmergencyActiveError("global emergency is active")
            if _is_false(await self._flag("allow_new_entries", "true")):
                raise GlobalPauseActiveError("global pause is active")
            _, locked_row, _ = await self._owned_account(user_id, account_id)
            if not _is_true(_row_value(locked_row, "enabled", 0)):
                raise StaleOperationError("account changed during resume")
            if not await self._runtime_registered(account_id):
                raise StaleOperationError("account runtime changed during resume")
            if await self._account_version(account_id) != validated_account_version:
                raise StaleOperationError("account credentials changed during resume")
            if (
                expected_account_version is not None
                and validated_account_version != expected_account_version
            ):
                raise ConfirmationExpiredError("confirmation account has changed")
            await self._call_required(
                self._settings,
                "patch_policy",
                account_id,
                enabled=True,
                allow_new_entries=True,
            )
            try:
                await self._call_required(self._runtime, "resume_account", account_id)
                await self._call_required(self._runtime, "reconcile_account", account_id)
            except Exception:
                with suppress(Exception):
                    await self._call_required(
                        self._settings,
                        "patch_policy",
                        account_id,
                        allow_new_entries=False,
                    )
                raise
        return await self.dashboard(context.user_id)

    @_control_audit_boundary("resume")
    async def resume(self, user_id: int, confirmation: Confirmation | None = None) -> DashboardDTO:
        try:
            context, _, _ = await self._owned_account(user_id)
            if confirmation is None:
                raise ConfirmationExpiredError("resume confirmation is required")
            record = await self._consume_confirmation(
                context.user_id, confirmation, expected=ConfirmationAction.RESUME
            )
            expected_version = record.account_version
            account_id = str(context.account_id)
            dashboard = await self._resume_account(
                context.user_id,
                account_id,
                expected_account_version=expected_version,
            )
            await self._record_system_event(
                account_id, kind="COPY_RESUMED", facts={"allow_new_entries": True}
            )
            return dashboard
        except _SAFE_ERRORS:
            raise
        except Exception:
            raise ServiceUnavailableError("resume operation is unavailable") from None

    async def begin_confirmation(
        self,
        user_id: int,
        action: ConfirmationAction,
        account_id: str | None = None,
    ) -> Confirmation:
        try:
            try:
                normalized_action = ConfirmationAction(action)
            except ValueError:
                raise ValidationError("confirmation action is invalid") from None
            if normalized_action is ConfirmationAction.EMERGENCY:
                raise AuthorizationError("follower emergency is admin-only")
            if normalized_action in {
                ConfirmationAction.GLOBAL_PAUSE,
                ConfirmationAction.GLOBAL_RESUME,
                ConfirmationAction.GLOBAL_EMERGENCY,
            }:
                context = await self._context(user_id, admin=True)
                if account_id is not None:
                    raise ValidationError("global confirmation cannot bind an account")
                bound_account = None
            else:
                context, _, _ = await self._owned_account(user_id, account_id)
                bound_account = str(context.account_id)
            account_version = (
                None if bound_account is None else await self._account_version(bound_account)
            )
            resume_context = None
            if normalized_action is ConfirmationAction.RESUME and bound_account is not None:
                resume_context = await self._resume_context(bound_account)
            now = self._now()
            expires = now + timedelta(seconds=self._confirmation_ttl)
            token = _new_confirmation_token()
            record = _ConfirmationRecord(
                user_id=context.user_id,
                action=normalized_action,
                account_id=bound_account,
                account_version=account_version,
                expires_at=expires,
            )
            # SEC-07: prune expired tokens on every insert and bound per-user +
            # global confirmation maps without cross-user eviction DoS.
            async with self._confirmation_lock:
                expired_tokens = [
                    key for key, item in self._confirmations.items() if item.expires_at <= now
                ]
                for key in expired_tokens:
                    self._confirmations.pop(key, None)
                user_tokens = [
                    key
                    for key, item in self._confirmations.items()
                    if item.user_id == context.user_id
                ]
                while len(user_tokens) >= MAX_CONFIRMATIONS_PER_USER:
                    self._confirmations.pop(user_tokens.pop(0), None)
                if len(self._confirmations) >= MAX_CONFIRMATIONS_GLOBAL:
                    raise ServiceUnavailableError("confirmation store is temporarily full")
                self._confirmations[token] = record
            return Confirmation(
                token=token,
                action=normalized_action,
                account_id=bound_account,
                expires_at=expires,
                resume_context=resume_context,
            )
        except _SAFE_ERRORS:
            raise
        except Exception:
            raise ServiceUnavailableError("confirmation is unavailable") from None

    async def _consume_confirmation(
        self,
        user_id: int,
        confirmation: Confirmation,
        *,
        expected: ConfirmationAction,
    ) -> _ConfirmationRecord:
        context_id = self._numeric_id(user_id)
        if context_id is None or not isinstance(confirmation, Confirmation):
            raise ConfirmationExpiredError("confirmation is invalid or expired")
        if (
            not isinstance(confirmation.token, str)
            or not confirmation.token
            or not confirmation.token.isascii()
            or len(confirmation.token.encode("utf-8")) > CONFIRMATION_TOKEN_MAX_BYTES
        ):
            raise ConfirmationExpiredError("confirmation is invalid or expired")
        try:
            action = ConfirmationAction(confirmation.action)
        except ValueError:
            raise ConfirmationExpiredError("confirmation is invalid or expired") from None
        if action is not expected:
            raise AuthorizationError("confirmation action is not authorized")
        now = self._now()
        async with self._confirmation_lock:
            record = self._confirmations.get(confirmation.token)
            if record is None:
                raise ConfirmationExpiredError("confirmation is invalid or expired")
            if record.expires_at <= now:
                self._confirmations.pop(confirmation.token, None)
                raise ConfirmationExpiredError("confirmation is invalid or expired")
            if record.user_id != context_id:
                # SEC-16: uniform 409 for missing, expired, or foreign tokens so
                # a caller cannot distinguish another user's live token from none.
                raise ConfirmationExpiredError("confirmation is invalid or expired")
            if record.action is not action or record.account_id != confirmation.account_id:
                raise AuthorizationError("confirmation scope is not authorized")
            self._confirmations.pop(confirmation.token, None)
        if record.account_id is not None:
            try:
                current_version = await self._account_version(record.account_id)
            except ServiceUnavailableError:
                raise ConfirmationExpiredError(
                    "confirmation account version is unavailable"
                ) from None
            if current_version != record.account_version:
                raise ConfirmationExpiredError("confirmation account has changed")
        return record

    async def _perform_disconnect(
        self,
        user_id: int,
        account_id: str,
        *,
        expected_account_version: str,
    ) -> DashboardDTO:
        await self._ensure_testnet()
        context, _, _ = await self._owned_account(user_id, account_id)
        lifecycle_factory = self._require_method(self._runtime, "follower_lifecycle")
        commit_disconnect = self._require_method(self._runtime, "commit_disconnect")
        async with self._account_lock(account_id), lifecycle_factory(account_id) as lifecycle:
            if await self._account_version(account_id) != expected_account_version:
                raise ConfirmationExpiredError("confirmation account has changed")
            self._require_method(lifecycle, "assert_safe_to_remove")
            self._require_method(lifecycle, "unpublish_after_commit")
            await self._call_required(
                self._settings,
                "patch_policy",
                account_id,
                allow_new_entries=False,
            )
            await self._call_required(lifecycle, "assert_safe_to_remove")
            result = await _maybe_await(commit_disconnect(account_id))
            if result is False:
                raise ServiceUnavailableError("disconnect commit was not completed")
            await self._call_required(lifecycle, "unpublish_after_commit")
        # SEC-02 (Seam B): fail any remaining queued notifications and evict live WS sessions.
        cancel_pending = getattr(self._outbox, "cancel_pending_for_account", None)
        if callable(cancel_pending):
            await _maybe_await(cancel_pending(account_id))
        await self._notify_account_disconnected(account_id)
        return await self.dashboard(context.user_id)

    @_control_audit_boundary("confirm_action")
    async def confirm_action(self, user_id: int, confirmation: Confirmation) -> DashboardDTO:
        try:
            if not isinstance(confirmation, Confirmation):
                raise ConfirmationExpiredError("confirmation is invalid or expired")
            action = ConfirmationAction(confirmation.action)
            if action is ConfirmationAction.EMERGENCY:
                raise AuthorizationError("follower emergency is admin-only")
            if action is ConfirmationAction.RESUME:
                context, _, _ = await self._owned_account(user_id, confirmation.account_id)
                record = await self._consume_confirmation(user_id, confirmation, expected=action)
                return await self._resume_account(
                    context.user_id,
                    str(context.account_id),
                    expected_account_version=record.account_version,
                )
            if action is ConfirmationAction.DISCONNECT:
                context, _, _ = await self._owned_account(user_id, confirmation.account_id)
                record = await self._consume_confirmation(user_id, confirmation, expected=action)
                if record.account_version is None:
                    raise ConfirmationExpiredError("confirmation account version is unavailable")
                return await self._perform_disconnect(
                    context.user_id,
                    str(context.account_id),
                    expected_account_version=record.account_version,
                )
            context = await self._context(user_id, admin=True)
            await self._consume_confirmation(user_id, confirmation, expected=action)
            if action is ConfirmationAction.GLOBAL_PAUSE:
                await self._perform_global_pause()
            elif action is ConfirmationAction.GLOBAL_RESUME:
                await self._perform_global_resume()
            elif action is ConfirmationAction.GLOBAL_EMERGENCY:
                await self._perform_global_emergency()
            else:
                raise ValidationError("confirmation action is invalid")
            return await self.dashboard(context.user_id)
        except _SAFE_ERRORS:
            raise
        except (ValueError, TypeError):
            raise ConfirmationExpiredError("confirmation is invalid or expired") from None
        except Exception:
            raise ServiceUnavailableError("confirmed operation is unavailable") from None
