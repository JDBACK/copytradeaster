"""Authorization, access-request submission, and account ownership checks."""

from __future__ import annotations

import inspect
import re
from typing import Any

from copytradeaster.application import audit as _a
from copytradeaster.application import models as m
from copytradeaster.application.audit import _is_true, _row_value, safe_boundary
from copytradeaster.storage.repositories import AccessRequestQueueFullError

ACCESS_REQUEST_RETRY_COOLDOWN_SECONDS = 60


def _accepts_max_pending(target: Any, method_name: str) -> bool:
    method = getattr(target, method_name, None)
    if not callable(method):
        return False
    try:
        params = inspect.signature(method).parameters
    except (TypeError, ValueError):
        return False
    return "max_pending" in params or any(
        p.kind is inspect.Parameter.VAR_KEYWORD for p in params.values()
    )


class AccessMixin:
    async def _optional_lookup(self, repo: Any, method: str, key: Any) -> Any | None:
        res = await self._call_optional(repo, method, key)
        return None if res is _a._MISSING else res

    async def _user_row(self, user_id: int) -> Any | None:
        return await self._optional_lookup(self._users, "get", user_id)

    async def _account_row(self, account_id: str) -> Any | None:
        return await self._optional_lookup(self._accounts, "get", account_id)

    async def _user_by_account(self, account_id: str) -> Any | None:
        return await self._optional_lookup(self._users, "by_account", account_id)

    @staticmethod
    def _access_request_dto(
        row: Any, *, decision_changed: bool = False, created: bool = False
    ) -> m.AccessRequestDTO:
        try:
            status = m.AccessRequestStatus(str(_row_value(row, "status")))
        except ValueError as exc:
            raise m.ServiceUnavailableError("access request status is invalid") from exc
        return m.AccessRequestDTO(
            int(_row_value(row, "id")),
            int(_row_value(row, "telegram_user_id")),
            int(_row_value(row, "chat_id")),
            status,
            _row_value(row, "username"),
            _row_value(row, "display_name"),
            _a._as_datetime(_row_value(row, "requested_at")),
            _a._as_datetime(_row_value(row, "decided_at")),
            decision_changed,
            created,
        )

    @staticmethod
    def _profile_username(value: str | None) -> str | None:
        text = None if value is None else value.strip().removeprefix("@")
        return text if text and re.fullmatch(r"[A-Za-z0-9_]{1,32}", text) else None

    @staticmethod
    def _profile_display_name(value: str | None) -> str | None:
        return None if value is None else (" ".join(str(value).split())[:64] or None)

    async def authorize(self, user_id: int, chat_id: int, chat_type: str) -> m.UserContext:
        uid, cid = self._numeric_id(user_id), self._numeric_id(chat_id)
        if uid is None or cid is None or chat_type != "private":
            return m.UserContext(uid or 0, cid or 0, allowed=False)
        try:
            row = await self._user_row(uid)
        except Exception:
            raise m.ServiceUnavailableError("authorization backend unavailable") from None
        if row is None or self._numeric_id(_row_value(row, "chat_id")) != cid:
            return m.UserContext(uid, cid, allowed=False)
        is_admin = uid in self._admin_ids
        allowed = is_admin or (
            str(_row_value(row, "role", "USER")) == m.UserRole.USER
            and _is_true(_row_value(row, "access_enabled", 1))
        )
        return m.UserContext(
            uid,
            cid,
            m.UserRole.ADMIN if is_admin else m.UserRole.USER,
            _row_value(row, "account_id") if allowed else None,
            allowed,
        )

    @safe_boundary("access request is unavailable")
    async def access_request(self, user_id: int) -> m.AccessRequestDTO | None:
        if (uid := self._numeric_id(user_id)) is None:
            raise m.ValidationError("Telegram user ID is invalid")
        row = await self._call_required(self._access_requests, "latest_for_user", uid)
        return None if row is None else self._access_request_dto(row)

    @safe_boundary("access request could not be submitted")
    async def submit_access_request(
        self, user_id: int, chat_id: int, *, username: str | None, display_name: str | None
    ) -> m.AccessRequestDTO:
        uid, cid = self._numeric_id(user_id), self._numeric_id(chat_id)
        if uid is None or cid is None:
            raise m.ValidationError("Telegram identity is invalid")
        if (cur := await self._user_row(uid)) is not None:
            if int(_row_value(cur, "chat_id", 0) or 0) != cid:
                raise m.AuthorizationError("private chat identity does not match")
            role = str(_row_value(cur, "role", "USER"))
            if uid in self._admin_ids or (
                role == m.UserRole.USER and _is_true(_row_value(cur, "access_enabled", 1))
            ):
                raise m.ValidationError("Telegram user already has access")
            raise m.AuthorizationError(
                "Telegram role cannot request access"
                if role != m.UserRole.USER
                else "Telegram user access has been revoked"
            )

        latest = await self._call_required(self._access_requests, "latest_for_user", uid)
        status = None if latest is None else str(_row_value(latest, "status"))
        if (
            status == "REJECTED"
            and (decided := _a._as_datetime(_row_value(latest, "decided_at"))) is not None
            and (self._now() - decided).total_seconds() < ACCESS_REQUEST_RETRY_COOLDOWN_SECONDS
        ):
            raise m.ValidationError("access request retry is temporarily limited")

        kw: dict[str, Any] = {
            "username": self._profile_username(username),
            "display_name": self._profile_display_name(display_name),
        }
        if _accepts_max_pending(self._access_requests, "create_pending_result"):
            kw["max_pending"] = _a.MAX_PENDING_ACCESS_REQUESTS
        elif status != "PENDING":
            pending = await self._call_optional(self._access_requests, "pending_count")
            if pending is not _a._MISSING and int(pending) >= _a.MAX_PENDING_ACCESS_REQUESTS:
                raise m.ServiceUnavailableError("access request queue is temporarily full")
        try:
            res = await self._call_optional(
                self._access_requests, "create_pending_result", uid, cid, **kw
            )
        except AccessRequestQueueFullError:
            raise m.ServiceUnavailableError("access request queue is temporarily full") from None
        if res is _a._MISSING:
            kw.pop("max_pending", None)
            row = await self._call_required(self._access_requests, "create_pending", uid, cid, **kw)
            return self._access_request_dto(row, created=False)
        try:
            row, created = res
        except (TypeError, ValueError) as exc:
            raise m.ServiceUnavailableError(
                "access request persistence returned an invalid result"
            ) from exc
        return self._access_request_dto(row, created=bool(created))

    async def _context(self, user_id: int, *, admin: bool = False) -> m.UserContext:
        if (uid := self._numeric_id(user_id)) is None:
            raise m.AuthorizationError("authorization required")
        is_admin = uid in self._admin_ids
        if admin and not is_admin:
            raise m.AuthorizationError("administrator authorization required")
        row = await self._user_row(uid)
        if not is_admin and (
            row is None
            or str(_row_value(row, "role", "USER")) != m.UserRole.USER
            or not _is_true(_row_value(row, "access_enabled", 1))
        ):
            raise m.AuthorizationError("user is not authorized")
        return m.UserContext(
            uid,
            int(_row_value(row, "chat_id", 0) or 0),
            m.UserRole.ADMIN if is_admin else m.UserRole.USER,
            _row_value(row, "account_id"),
            True,
        )

    async def _owned_account(
        self, user_id: int, account_id: str | None = None, *, allow_disabled: bool = False
    ) -> tuple[m.UserContext, Any, Any]:
        ctx = await self._context(user_id)
        owned_id = str(ctx.account_id or "")
        if not owned_id or (account_id is not None and account_id != owned_id):
            raise m.AuthorizationError("account ownership check failed")
        row = await self._account_row(owned_id)
        if row is None or str(_row_value(row, "role", "")) != "follower":
            raise m.AuthorizationError("account ownership check failed")
        if str(_row_value(row, "execution_mode", "REAL") or "REAL") != "REAL":
            raise m.ServiceUnavailableError("REAL testnet account is required")
        if not allow_disabled and not _is_true(_row_value(row, "enabled", 0)):
            raise m.AuthorizationError("account is disconnected")
        owner = await self._user_by_account(owned_id)
        if owner is None or int(_row_value(owner, "telegram_user_id", -1)) != user_id:
            raise m.AuthorizationError("account ownership check failed")
        return ctx, row, owner

    async def _account_view_context(
        self, user_id: int
    ) -> tuple[m.UserContext, str | None, Any | None, m.SystemState]:
        ctx = await self._context(user_id)
        aid = str(ctx.account_id) if ctx.account_id else None
        row = None
        if aid is not None:
            ctx, row, _ = await self._owned_account(user_id, aid, allow_disabled=True)
        return ctx, aid, row, await self._presentation_state()
