"""Administrator control-plane operations, user management, and global controls."""

from __future__ import annotations

import secrets
from collections.abc import Awaitable, Callable, Sequence
from contextlib import suppress
from typing import Any

from copytradeaster.application import audit as _a
from copytradeaster.application import models as m
from copytradeaster.application.audit import (
    _control_audit_boundary,
    _is_false,
    _is_true,
    _row_value,
    safe_boundary,
)
from copytradeaster.onboarding.models import mask_address

ADMIN_PAGE_SIZE = 10
_CA = m.ConfirmationAction


class AdminMixin:
    async def _close_global_entries(self, *, extra_flags: tuple[tuple[str, str], ...] = ()) -> None:
        self._require_method(self._runtime, "pause_entries")
        self._require_method(self._runtime, "reopen_entries_while_paused")
        for key, value in extra_flags:
            await self._set_flag(key, value)
        await self._set_flag("allow_new_entries", "false")
        await self._rt("pause_entries")
        await self._rt("reopen_entries_while_paused")

    async def _perform_global_pause(self) -> None:
        await self._ensure_testnet()
        async with self._global_mutation_lock:
            await self._close_global_entries()

    async def _perform_global_resume(self) -> None:
        await self._ensure_testnet()
        async with self._global_mutation_lock:
            self._require_method(self._runtime, "resume_entries")
            await self._set_flag("allow_new_entries", "true")
            try:
                await self._rt("resume_entries")
            except Exception:
                with suppress(Exception):
                    await self._set_flag("allow_new_entries", "false")
                raise
            await self._set_flag("emergency_active", "false")

    async def _perform_global_emergency(self) -> None:
        await self._ensure_testnet()
        op_id = secrets.token_hex(16)
        self._require_method(self._emergency, "emergency_global")
        async with self._global_mutation_lock:
            await self._close_global_entries(
                extra_flags=(("emergency_active", "true"), ("emergency_operation_id", op_id))
            )
            ids = tuple(str(_row_value(r, "id")) for r in await self._accounts_for_admin())
            report = await self._call_required(
                self._emergency, "emergency_global", ids, operation_id=op_id
            )
            if report is False or getattr(report, "success", True) is False:
                raise m.ServiceUnavailableError("control operation was not completed")

    @safe_boundary("admin dashboard is unavailable")
    async def admin_dashboard(self, user_id: int) -> m.AdminDashboardDTO:
        await self._context(user_id, admin=True)
        rows = await self._accounts_for_admin()
        counts = await self._call_required(self._outbox, "counts")
        pending = await self._call_required(self._access_requests, "pending_count")
        masters = await self._call_optional(self._accounts, "get_all", role="master")
        master = None if masters is _a._MISSING else next(iter(masters), None)
        masked = (
            None if master is None else mask_address(str(_row_value(master, "user_address", "")))
        )
        return m.AdminDashboardDTO(
            await self._system_state(),
            _is_false(await self._flag("allow_new_entries", "true")),
            _is_true(await self._flag("emergency_active")),
            len(rows),
            int(_row_value(counts, "PENDING", 0) or 0),
            int(_row_value(counts, "FAILED", 0) or 0),
            int(pending),
            masked,
        )

    async def _accounts_for_admin(self) -> list[Any]:
        res = await self._call_optional(self._accounts, "get_all", role="follower")
        if res is not _a._MISSING:
            return [
                r
                for r in res
                if str(_row_value(r, "role", "follower")) == "follower"
                and _is_true(_row_value(r, "enabled", 0))
            ]
        fetchall = getattr(getattr(self._runtime, "db", None), "fetchall", None)
        if fetchall is None:
            raise m.ServiceUnavailableError("account list is unavailable")
        sql = "SELECT id, role, enabled FROM accounts WHERE role='follower' AND enabled=1"
        return list(await fetchall(sql))

    async def _admin_page(self, user_id: int, page: int) -> int:
        await self._context(user_id, admin=True)
        if type(page) is not int or page < 0:
            raise m.ValidationError("admin page is invalid")
        return page

    @staticmethod
    def _page_result[P, T](cls: type[P], page: int, rows: Sequence[Any], items: tuple[T, ...]) -> P:
        return cls(items, page, page > 0, len(rows) > ADMIN_PAGE_SIZE)

    async def _admin_paged_rows(
        self, user_id: int, page: int, repo: Any, method: str
    ) -> tuple[int, Sequence[Any]]:
        page = await self._admin_page(user_id, page)
        sz = ADMIN_PAGE_SIZE
        return page, await self._call_required(repo, method, limit=sz + 1, offset=page * sz)

    @safe_boundary("admin user list is unavailable")
    async def admin_users(self, user_id: int, page: int = 0) -> m.AdminUserPage:
        page, rows = await self._admin_paged_rows(user_id, page, self._users, "get_all")
        items = tuple(
            m.AdminUserItem(
                int(_row_value(r, "telegram_user_id")),
                _row_value(r, "account_id") is not None,
                bool(_row_value(r, "notifications_enabled", 1)),
                _is_true(_row_value(r, "access_enabled", 1)),
                int(_row_value(r, "telegram_user_id")) in self._admin_ids,
            )
            for r in rows[:ADMIN_PAGE_SIZE]
        )
        return self._page_result(m.AdminUserPage, page, rows, items)

    @_control_audit_boundary("admin_allow_user")
    @safe_boundary("Telegram user access could not be granted")
    async def admin_allow_user(self, user_id: int, target_user_id: int) -> m.AdminUserPage:
        await self._context(user_id, admin=True)
        if (target := self._numeric_id(target_user_id)) is None:
            raise m.ValidationError("Telegram user ID is invalid")
        await self._call_required(self._users, "upsert", target, target, access_enabled=True)
        return await self.admin_users(user_id)

    @_control_audit_boundary("admin_set_user_access")
    @safe_boundary("Telegram user access could not be changed")
    async def admin_set_user_access(
        self, user_id: int, target_user_id: int, enabled: bool
    ) -> m.AdminUserPage:
        await self._context(user_id, admin=True)
        if (target := self._numeric_id(target_user_id)) is None or not isinstance(enabled, bool):
            raise m.ValidationError("Telegram user access setting is invalid")
        if not enabled and target in self._admin_ids:
            raise m.ValidationError("configured administrator access cannot be revoked")
        if await self._user_row(target) is None:
            raise m.ValidationError("Telegram user is unknown")
        await self._call_required(self._users, "set_access_enabled", target, enabled)
        if not enabled:
            await self._notify_access_revoked(target)
        return await self.admin_users(user_id)

    @safe_boundary("access request list is unavailable")
    async def admin_access_requests(self, user_id: int, page: int = 0) -> m.AdminAccessRequestPage:
        page, rows = await self._admin_paged_rows(user_id, page, self._access_requests, "pending")
        items = tuple(self._access_request_dto(r) for r in rows[:ADMIN_PAGE_SIZE])
        return self._page_result(m.AdminAccessRequestPage, page, rows, items)

    @_control_audit_boundary("admin_decide_access")
    @safe_boundary("access request decision could not be saved")
    async def admin_decide_access(
        self, user_id: int, request_id: int, *, approve: bool
    ) -> m.AccessRequestDTO:
        await self._context(user_id, admin=True)
        if (req_id := self._numeric_id(request_id)) is None or not isinstance(approve, bool):
            raise m.ValidationError("access request decision is invalid")
        try:
            row, changed = await self._call_required(
                self._access_requests, "decide", req_id, user_id, approve=approve
            )
        except KeyError:
            raise m.ValidationError("access request is unknown") from None
        return self._access_request_dto(row, decision_changed=bool(changed))

    @safe_boundary("admin follower list is unavailable")
    async def admin_followers(self, user_id: int, page: int = 0) -> m.AdminFollowerPage:
        page = await self._admin_page(user_id, page)
        sz = ADMIN_PAGE_SIZE
        selected = (await self._accounts_for_admin())[page * sz : page * sz + sz + 1]
        halted = _is_false(await self._flag("allow_new_entries", "true")) or _is_true(
            await self._flag("emergency_active")
        )
        items: list[m.AdminFollowerItem] = []
        for row in selected[:sz]:
            aid = str(_row_value(row, "id"))
            owner = await self._user_by_account(aid)
            pol = await self._call_optional(self._settings, "get_policy", aid)
            reg = await self._runtime_registered(aid)
            st = (
                m.CopyState.DEGRADED
                if not reg or pol in (_a._MISSING, None)
                else m.CopyState.PAUSED
                if halted or not _is_true(_row_value(pol, "allow_new_entries", 0))
                else m.CopyState.ACTIVE
            )
            items.append(
                m.AdminFollowerItem(
                    aid,
                    _a._int_or_none(_row_value(owner, "telegram_user_id")),
                    mask_address(str(_row_value(row, "user_address", ""))),
                    st,
                    _a._decimal_or_none(_row_value(pol, "risk_percent")),
                )
            )
        return self._page_result(m.AdminFollowerPage, page, selected, tuple(items))

    @_control_audit_boundary("admin_reconcile")
    @safe_boundary("admin reconcile is unavailable")
    async def admin_reconcile(
        self, user_id: int, account_id: str | None = None
    ) -> m.AdminDashboardDTO:
        await self._context(user_id, admin=True)
        await self._ensure_testnet()
        if account_id is not None:
            row = await self._account_row(account_id)
            if row is None or str(_row_value(row, "role", "")) != "follower":
                raise m.ValidationError("account is invalid")
            await self._rt("reconcile_account", account_id)
        else:
            await self._rt("reconcile_all")
        return await self.admin_dashboard(user_id)

    async def _run_admin_global(
        self,
        user_id: int,
        conf: m.Confirmation | None,
        expected: m.ConfirmationAction,
        perform: Callable[[], Awaitable[None]],
    ) -> m.AdminDashboardDTO:
        await self._context(user_id, admin=True)
        if conf is None:
            raise m.ConfirmationExpiredError("admin confirmation is required")
        await self._consume_confirmation(user_id, conf, expected=expected)
        await perform()
        return await self.admin_dashboard(user_id)

    @_control_audit_boundary("admin_pause")
    @safe_boundary("admin pause is unavailable")
    async def admin_pause(
        self, user_id: int, confirmation: m.Confirmation | None = None
    ) -> m.AdminDashboardDTO:
        return await self._run_admin_global(
            user_id, confirmation, _CA.GLOBAL_PAUSE, self._perform_global_pause
        )

    @_control_audit_boundary("admin_resume")
    @safe_boundary("admin resume is unavailable")
    async def admin_resume(
        self, user_id: int, confirmation: m.Confirmation | None = None
    ) -> m.AdminDashboardDTO:
        return await self._run_admin_global(
            user_id, confirmation, _CA.GLOBAL_RESUME, self._perform_global_resume
        )

    @_control_audit_boundary("admin_emergency")
    @safe_boundary("admin emergency is unavailable")
    async def admin_emergency(
        self, user_id: int, confirmation: m.Confirmation | None = None
    ) -> m.AdminDashboardDTO:
        return await self._run_admin_global(
            user_id, confirmation, _CA.GLOBAL_EMERGENCY, self._perform_global_emergency
        )
