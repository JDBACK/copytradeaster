"""Administrator control-plane operations, user management, and global controls."""

from __future__ import annotations

import secrets
from contextlib import suppress
from typing import Any

from copytradeaster.application.audit import (
    _MISSING,
    _SAFE_ERRORS,
    ADMIN_PAGE_SIZE,
    _control_audit_boundary,
    _decimal_or_none,
    _int_or_none,
    _is_false,
    _is_true,
    _require_successful_control,
    _row_value,
)
from copytradeaster.application.models import (
    AccessRequestDTO,
    AdminAccessRequestPage,
    AdminDashboardDTO,
    AdminFollowerItem,
    AdminFollowerPage,
    AdminUserItem,
    AdminUserPage,
    Confirmation,
    ConfirmationAction,
    ConfirmationExpiredError,
    CopyState,
    ServiceUnavailableError,
    ValidationError,
)
from copytradeaster.onboarding.models import mask_address


class AdminMixin:
    """Admin dashboards, user access decisions, reconciliation, and global controls."""

    async def _perform_global_pause(self) -> None:
        await self._ensure_testnet()
        async with self._global_mutation_lock:
            self._require_method(self._runtime, "pause_entries")
            self._require_method(self._runtime, "reopen_entries_while_paused")
            await self._set_flag("allow_new_entries", "false")
            await self._call_required(self._runtime, "pause_entries")
            await self._call_required(self._runtime, "reopen_entries_while_paused")

    async def _perform_global_resume(self) -> None:
        await self._ensure_testnet()
        async with self._global_mutation_lock:
            self._require_method(self._runtime, "resume_entries")
            await self._set_flag("allow_new_entries", "true")
            try:
                await self._call_required(self._runtime, "resume_entries")
            except Exception:
                with suppress(Exception):
                    await self._set_flag("allow_new_entries", "false")
                raise
            await self._set_flag("emergency_active", "false")

    async def _perform_global_emergency(self) -> None:
        await self._ensure_testnet()
        operation_id = secrets.token_hex(16)
        controller = self._emergency
        self._require_method(controller, "emergency_global")
        async with self._global_mutation_lock:
            self._require_method(self._runtime, "pause_entries")
            self._require_method(self._runtime, "reopen_entries_while_paused")
            await self._set_flag("emergency_active", "true")
            await self._set_flag("allow_new_entries", "false")
            await self._set_flag("emergency_operation_id", operation_id)
            await self._call_required(self._runtime, "pause_entries")
            await self._call_required(self._runtime, "reopen_entries_while_paused")
            rows = await self._accounts_for_admin()
            account_ids = tuple(str(_row_value(row, "id")) for row in rows)
            report = await self._call_required(
                controller,
                "emergency_global",
                account_ids,
                operation_id=operation_id,
            )
            _require_successful_control(report)

    async def admin_dashboard(self, user_id: int) -> AdminDashboardDTO:
        try:
            await self._context(user_id, admin=True)
            rows = await self._accounts_for_admin()
            counts = await self._call_required(self._outbox, "counts")
            pending_access = await self._call_required(
                self._access_requests,
                "pending_count",
            )
            masters = await self._call_optional(self._accounts, "get_all", role="master")
            master_row = None if masters is _MISSING else next(iter(masters), None)
            return AdminDashboardDTO(
                system_state=await self._system_state(),
                global_pause=_is_false(await self._flag("allow_new_entries", "true")),
                global_emergency=_is_true(await self._flag("emergency_active")),
                accounts_count=len(rows),
                outbox_pending=int(_row_value(counts, "PENDING", 0) or 0),
                outbox_failed=int(_row_value(counts, "FAILED", 0) or 0),
                pending_access_requests=int(pending_access),
                master_account_masked=(
                    None
                    if master_row is None
                    else mask_address(str(_row_value(master_row, "user_address", "")))
                ),
                message=None,
            )
        except _SAFE_ERRORS:
            raise
        except Exception:
            raise ServiceUnavailableError("admin dashboard is unavailable") from None

    async def _accounts_for_admin(self) -> list[Any]:
        result = await self._call_optional(self._accounts, "get_all", role="follower")
        if result is not _MISSING:
            return [
                row
                for row in result
                if str(_row_value(row, "role", "follower")) == "follower"
                and _is_true(_row_value(row, "enabled", 0))
            ]
        db = getattr(self._runtime, "db", None)
        fetchall = getattr(db, "fetchall", None)
        if fetchall is None:
            raise ServiceUnavailableError("account list is unavailable")
        return list(
            await fetchall(
                "SELECT id, role, enabled FROM accounts WHERE role='follower' AND enabled=1"
            )
        )

    @staticmethod
    def _page_number(page: int) -> int:
        if isinstance(page, bool) or not isinstance(page, int) or page < 0:
            raise ValidationError("admin page is invalid")
        return page

    async def admin_users(self, user_id: int, page: int = 0) -> AdminUserPage:
        try:
            await self._context(user_id, admin=True)
            page = self._page_number(page)
            rows = await self._call_required(
                self._users,
                "get_all",
                limit=ADMIN_PAGE_SIZE + 1,
                offset=page * ADMIN_PAGE_SIZE,
            )
            has_next = len(rows) > ADMIN_PAGE_SIZE
            items = tuple(
                AdminUserItem(
                    user_id=int(_row_value(row, "telegram_user_id")),
                    account_connected=_row_value(row, "account_id") is not None,
                    notifications_enabled=bool(_row_value(row, "notifications_enabled", 1)),
                    access_enabled=_is_true(_row_value(row, "access_enabled", 1)),
                    is_admin=int(_row_value(row, "telegram_user_id")) in self._admin_ids,
                )
                for row in rows[:ADMIN_PAGE_SIZE]
            )
            return AdminUserPage(
                items=items,
                page=page,
                has_previous=page > 0,
                has_next=has_next,
            )
        except _SAFE_ERRORS:
            raise
        except Exception:
            raise ServiceUnavailableError("admin user list is unavailable") from None

    @_control_audit_boundary("admin_allow_user")
    async def admin_allow_user(self, user_id: int, target_user_id: int) -> AdminUserPage:
        try:
            await self._context(user_id, admin=True)
            target = self._numeric_id(target_user_id)
            if target is None:
                raise ValidationError("Telegram user ID is invalid")
            await self._call_required(
                self._users,
                "upsert",
                target,
                target,
                access_enabled=True,
            )
            return await self.admin_users(user_id)
        except _SAFE_ERRORS:
            raise
        except Exception:
            raise ServiceUnavailableError("Telegram user access could not be granted") from None

    @_control_audit_boundary("admin_set_user_access")
    async def admin_set_user_access(
        self,
        user_id: int,
        target_user_id: int,
        enabled: bool,
    ) -> AdminUserPage:
        try:
            await self._context(user_id, admin=True)
            target = self._numeric_id(target_user_id)
            if target is None or not isinstance(enabled, bool):
                raise ValidationError("Telegram user access setting is invalid")
            if not enabled and target in self._admin_ids:
                raise ValidationError("configured administrator access cannot be revoked")
            if await self._user_row(target) is None:
                raise ValidationError("Telegram user is unknown")
            await self._call_required(self._users, "set_access_enabled", target, enabled)
            if not enabled:
                # SEC-02 (Seam B): evict any active live presentation sessions.
                await self._notify_access_revoked(target)
            return await self.admin_users(user_id)
        except _SAFE_ERRORS:
            raise
        except Exception:
            raise ServiceUnavailableError("Telegram user access could not be changed") from None

    async def admin_access_requests(
        self,
        user_id: int,
        page: int = 0,
    ) -> AdminAccessRequestPage:
        try:
            await self._context(user_id, admin=True)
            page = self._page_number(page)
            rows = await self._call_required(
                self._access_requests,
                "pending",
                limit=ADMIN_PAGE_SIZE + 1,
                offset=page * ADMIN_PAGE_SIZE,
            )
            return AdminAccessRequestPage(
                items=tuple(self._access_request_dto(row) for row in rows[:ADMIN_PAGE_SIZE]),
                page=page,
                has_previous=page > 0,
                has_next=len(rows) > ADMIN_PAGE_SIZE,
            )
        except _SAFE_ERRORS:
            raise
        except Exception:
            raise ServiceUnavailableError("access request list is unavailable") from None

    @_control_audit_boundary("admin_decide_access")
    async def admin_decide_access(
        self,
        user_id: int,
        request_id: int,
        *,
        approve: bool,
    ) -> AccessRequestDTO:
        try:
            await self._context(user_id, admin=True)
            normalized_request = self._numeric_id(request_id)
            if normalized_request is None or not isinstance(approve, bool):
                raise ValidationError("access request decision is invalid")
            result = await self._call_required(
                self._access_requests,
                "decide",
                normalized_request,
                user_id,
                approve=approve,
            )
            row, changed = result
            return self._access_request_dto(row, decision_changed=bool(changed))
        except KeyError:
            raise ValidationError("access request is unknown") from None
        except _SAFE_ERRORS:
            raise
        except Exception:
            raise ServiceUnavailableError("access request decision could not be saved") from None

    async def admin_followers(self, user_id: int, page: int = 0) -> AdminFollowerPage:
        try:
            await self._context(user_id, admin=True)
            page = self._page_number(page)
            rows = await self._accounts_for_admin()
            start = page * ADMIN_PAGE_SIZE
            selected = rows[start : start + ADMIN_PAGE_SIZE + 1]
            global_paused = _is_false(await self._flag("allow_new_entries", "true"))
            global_emergency = _is_true(await self._flag("emergency_active"))
            items: list[AdminFollowerItem] = []
            for row in selected[:ADMIN_PAGE_SIZE]:
                account_id = str(_row_value(row, "id"))
                owner = await self._user_by_account(account_id)
                policy = await self._call_optional(self._settings, "get_policy", account_id)
                registered = await self._runtime_registered(account_id)
                if not registered or policy is _MISSING or policy is None:
                    state = CopyState.DEGRADED
                elif (
                    global_paused
                    or global_emergency
                    or not _is_true(_row_value(policy, "allow_new_entries", 0))
                ):
                    state = CopyState.PAUSED
                else:
                    state = CopyState.ACTIVE
                items.append(
                    AdminFollowerItem(
                        account_id=account_id,
                        owner_user_id=_int_or_none(_row_value(owner, "telegram_user_id")),
                        account_masked=mask_address(str(_row_value(row, "user_address", ""))),
                        copy_state=state,
                        risk_percent=_decimal_or_none(_row_value(policy, "risk_percent")),
                    )
                )
            return AdminFollowerPage(
                items=tuple(items),
                page=page,
                has_previous=page > 0,
                has_next=len(selected) > ADMIN_PAGE_SIZE,
            )
        except _SAFE_ERRORS:
            raise
        except Exception:
            raise ServiceUnavailableError("admin follower list is unavailable") from None

    @_control_audit_boundary("admin_reconcile")
    async def admin_reconcile(
        self, user_id: int, account_id: str | None = None
    ) -> AdminDashboardDTO:
        try:
            await self._context(user_id, admin=True)
            await self._ensure_testnet()
            if account_id is not None:
                row = await self._account_row(account_id)
                if row is None or str(_row_value(row, "role", "")) != "follower":
                    raise ValidationError("account is invalid")
                await self._call_required(
                    self._runtime,
                    "reconcile_account",
                    account_id,
                )
            else:
                await self._call_required(
                    self._runtime,
                    "reconcile_all",
                )
            return await self.admin_dashboard(user_id)
        except _SAFE_ERRORS:
            raise
        except Exception:
            raise ServiceUnavailableError("admin reconcile is unavailable") from None

    @_control_audit_boundary("admin_pause")
    async def admin_pause(
        self, user_id: int, confirmation: Confirmation | None = None
    ) -> AdminDashboardDTO:
        try:
            await self._context(user_id, admin=True)
            if confirmation is None:
                raise ConfirmationExpiredError("admin confirmation is required")
            await self._consume_confirmation(
                user_id, confirmation, expected=ConfirmationAction.GLOBAL_PAUSE
            )
            await self._perform_global_pause()
            return await self.admin_dashboard(user_id)
        except _SAFE_ERRORS:
            raise
        except Exception:
            raise ServiceUnavailableError("admin pause is unavailable") from None

    @_control_audit_boundary("admin_resume")
    async def admin_resume(
        self, user_id: int, confirmation: Confirmation | None = None
    ) -> AdminDashboardDTO:
        try:
            await self._context(user_id, admin=True)
            if confirmation is None:
                raise ConfirmationExpiredError("admin confirmation is required")
            await self._consume_confirmation(
                user_id, confirmation, expected=ConfirmationAction.GLOBAL_RESUME
            )
            await self._perform_global_resume()
            return await self.admin_dashboard(user_id)
        except _SAFE_ERRORS:
            raise
        except Exception:
            raise ServiceUnavailableError("admin resume is unavailable") from None

    @_control_audit_boundary("admin_emergency")
    async def admin_emergency(
        self, user_id: int, confirmation: Confirmation | None = None
    ) -> AdminDashboardDTO:
        try:
            await self._context(user_id, admin=True)
            if confirmation is None:
                raise ConfirmationExpiredError("admin confirmation is required")
            await self._consume_confirmation(
                user_id, confirmation, expected=ConfirmationAction.GLOBAL_EMERGENCY
            )
            await self._perform_global_emergency()
            return await self.admin_dashboard(user_id)
        except _SAFE_ERRORS:
            raise
        except Exception:
            raise ServiceUnavailableError("admin emergency is unavailable") from None
