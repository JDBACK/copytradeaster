"""Authorization, access-request submission, and account ownership checks."""

from __future__ import annotations

import inspect
import re
from typing import Any

from copytradeaster.application.audit import (
    _MISSING,
    _SAFE_ERRORS,
    ACCESS_REQUEST_RETRY_COOLDOWN_SECONDS,
    MAX_PENDING_ACCESS_REQUESTS,
    _as_datetime,
    _is_true,
    _row_value,
)
from copytradeaster.application.models import (
    AccessRequestDTO,
    AccessRequestStatus,
    AuthorizationError,
    ServiceUnavailableError,
    UserContext,
    UserRole,
    ValidationError,
)
from copytradeaster.storage.repositories import AccessRequestQueueFullError


def _accepts_max_pending(target: Any, method_name: str) -> bool:
    method = getattr(target, method_name, None)
    if method is None or not callable(method):
        return False
    try:
        params = inspect.signature(method).parameters
    except (TypeError, ValueError):
        return False
    return "max_pending" in params or any(
        param.kind is inspect.Parameter.VAR_KEYWORD for param in params.values()
    )


class AccessMixin:
    """User authorization, captcha-qualified access requests, and tenant checks."""

    async def _user_row(self, user_id: int) -> Any | None:
        result = await self._call_optional(self._users, "get", user_id)
        return None if result is _MISSING else result

    async def _account_row(self, account_id: str) -> Any | None:
        result = await self._call_optional(self._accounts, "get", account_id)
        return None if result is _MISSING else result

    async def _user_by_account(self, account_id: str) -> Any | None:
        result = await self._call_optional(self._users, "by_account", account_id)
        return None if result is _MISSING else result

    @staticmethod
    def _access_request_dto(
        row: Any,
        *,
        decision_changed: bool = False,
        created: bool = False,
    ) -> AccessRequestDTO:
        try:
            status = AccessRequestStatus(str(_row_value(row, "status")))
        except ValueError as exc:
            raise ServiceUnavailableError("access request status is invalid") from exc
        return AccessRequestDTO(
            request_id=int(_row_value(row, "id")),
            user_id=int(_row_value(row, "telegram_user_id")),
            chat_id=int(_row_value(row, "chat_id")),
            status=status,
            username=_row_value(row, "username"),
            display_name=_row_value(row, "display_name"),
            requested_at=_as_datetime(_row_value(row, "requested_at")),
            decided_at=_as_datetime(_row_value(row, "decided_at")),
            decision_changed=decision_changed,
            created=created,
        )

    @staticmethod
    def _profile_username(value: str | None) -> str | None:
        if value is None:
            return None
        text = value.strip().removeprefix("@")
        return text if re.fullmatch(r"[A-Za-z0-9_]{1,32}", text) else None

    @staticmethod
    def _profile_display_name(value: str | None) -> str | None:
        if value is None:
            return None
        text = " ".join(str(value).split())[:64]
        return text or None

    async def authorize(self, user_id: int, chat_id: int, chat_type: str) -> UserContext:
        """Return a neutral deny context for non-private/unknown identities.

        ``access_enabled`` is the sole interactive authorization boundary;
        ``blocked_at`` is notification-mute / Telegram 403 state and is never
        checked here.
        """
        normalized_user = self._numeric_id(user_id)
        normalized_chat = self._numeric_id(chat_id)
        if normalized_user is None or normalized_chat is None or chat_type != "private":
            return UserContext(
                user_id=normalized_user or 0,
                chat_id=normalized_chat or 0,
                allowed=False,
            )
        try:
            row = await self._user_row(normalized_user)
        except Exception:
            # A storage/backend failure is not an unknown user.  Returning a
            # neutral deny context here would let the Telegram boundary treat
            # an unavailable authorization store as a guest and expose the
            # public captcha/request flow.
            raise ServiceUnavailableError("authorization backend unavailable") from None
        stored_chat_id = self._numeric_id(_row_value(row, "chat_id"))
        if row is None or stored_chat_id != normalized_chat:
            return UserContext(
                user_id=normalized_user,
                chat_id=normalized_chat,
                allowed=False,
            )
        if normalized_user in self._admin_ids:
            return UserContext(
                user_id=normalized_user,
                chat_id=normalized_chat,
                role=UserRole.ADMIN,
                account_id=_row_value(row, "account_id"),
                allowed=True,
            )
        if str(_row_value(row, "role", "USER")) == UserRole.USER and _is_true(
            _row_value(row, "access_enabled", 1)
        ):
            return UserContext(
                user_id=normalized_user,
                chat_id=normalized_chat,
                account_id=_row_value(row, "account_id"),
                allowed=True,
            )
        return UserContext(
            user_id=normalized_user,
            chat_id=normalized_chat,
            allowed=False,
        )

    async def access_request(self, user_id: int) -> AccessRequestDTO | None:
        """Return the latest request without granting access to other use cases."""
        normalized = self._numeric_id(user_id)
        if normalized is None:
            raise ValidationError("Telegram user ID is invalid")
        try:
            row = await self._call_required(
                self._access_requests,
                "latest_for_user",
                normalized,
            )
            return None if row is None else self._access_request_dto(row)
        except _SAFE_ERRORS:
            raise
        except Exception:
            raise ServiceUnavailableError("access request is unavailable") from None

    async def submit_access_request(
        self,
        user_id: int,
        chat_id: int,
        *,
        username: str | None,
        display_name: str | None,
    ) -> AccessRequestDTO:
        """Persist one captcha-qualified request; no access is granted here."""
        normalized_user = self._numeric_id(user_id)
        normalized_chat = self._numeric_id(chat_id)
        if normalized_user is None or normalized_chat is None:
            raise ValidationError("Telegram identity is invalid")
        try:
            current = await self._user_row(normalized_user)
            if current is not None:
                if int(_row_value(current, "chat_id", 0) or 0) != normalized_chat:
                    raise AuthorizationError("private chat identity does not match")
                role = str(_row_value(current, "role", "USER"))
                if normalized_user in self._admin_ids or (
                    role == UserRole.USER and _is_true(_row_value(current, "access_enabled", 1))
                ):
                    raise ValidationError("Telegram user already has access")
                if role != UserRole.USER:
                    raise AuthorizationError("Telegram role cannot request access")
                # SEC-14: an existing user whose access was revoked
                # (access_enabled == 0) cannot bypass revocation by filing a new
                # access request.  Never gate on blocked_at (notification mute).
                raise AuthorizationError("Telegram user access has been revoked")
            latest = await self._call_required(
                self._access_requests,
                "latest_for_user",
                normalized_user,
            )
            if latest is not None and str(_row_value(latest, "status")) == "REJECTED":
                decided_at = _as_datetime(_row_value(latest, "decided_at"))
                if (
                    decided_at is not None
                    and (self._now() - decided_at).total_seconds()
                    < ACCESS_REQUEST_RETRY_COOLDOWN_SECONDS
                ):
                    raise ValidationError("access request retry is temporarily limited")
            already_pending = latest is not None and str(_row_value(latest, "status")) == "PENDING"
            safe_username = self._profile_username(username)
            safe_display = self._profile_display_name(display_name)
            # The result flag is part of the persistence boundary, not a
            # process-local guess: duplicate callbacks may pass the read above
            # concurrently.  Keep compatibility with small injected repository
            # doubles that expose only create_pending or omit max_pending.
            supports_cap = _accepts_max_pending(self._access_requests, "create_pending_result")
            if not supports_cap and not already_pending:
                pending_count = await self._call_optional(self._access_requests, "pending_count")
                if pending_count is not _MISSING and int(pending_count) >= (
                    MAX_PENDING_ACCESS_REQUESTS
                ):
                    raise ServiceUnavailableError("access request queue is temporarily full")
            try:
                if supports_cap:
                    result = await self._call_optional(
                        self._access_requests,
                        "create_pending_result",
                        normalized_user,
                        normalized_chat,
                        username=safe_username,
                        display_name=safe_display,
                        max_pending=MAX_PENDING_ACCESS_REQUESTS,
                    )
                else:
                    result = await self._call_optional(
                        self._access_requests,
                        "create_pending_result",
                        normalized_user,
                        normalized_chat,
                        username=safe_username,
                        display_name=safe_display,
                    )
            except AccessRequestQueueFullError:
                raise ServiceUnavailableError("access request queue is temporarily full") from None
            if result is _MISSING:
                row = await self._call_required(
                    self._access_requests,
                    "create_pending",
                    normalized_user,
                    normalized_chat,
                    username=safe_username,
                    display_name=safe_display,
                )
                created = False
            else:
                try:
                    row, created = result
                except (TypeError, ValueError) as exc:
                    raise ServiceUnavailableError(
                        "access request persistence returned an invalid result"
                    ) from exc
            return self._access_request_dto(row, created=bool(created))
        except _SAFE_ERRORS:
            raise
        except Exception:
            raise ServiceUnavailableError("access request could not be submitted") from None

    async def _context(self, user_id: int, *, admin: bool = False) -> UserContext:
        normalized = self._numeric_id(user_id)
        if normalized is None:
            raise AuthorizationError("authorization required")
        if admin and normalized not in self._admin_ids:
            raise AuthorizationError("administrator authorization required")
        row = await self._user_row(normalized)
        if normalized in self._admin_ids:
            return UserContext(
                user_id=normalized,
                chat_id=int(_row_value(row, "chat_id", 0) or 0),
                role=UserRole.ADMIN,
                account_id=_row_value(row, "account_id"),
                allowed=True,
            )
        if (
            row is None
            or str(_row_value(row, "role", "USER")) != UserRole.USER
            or not _is_true(_row_value(row, "access_enabled", 1))
        ):
            raise AuthorizationError("user is not authorized")
        return UserContext(
            user_id=normalized,
            chat_id=int(_row_value(row, "chat_id", 0) or 0),
            account_id=_row_value(row, "account_id"),
            allowed=True,
        )

    async def _owned_account(
        self,
        user_id: int,
        account_id: str | None = None,
        *,
        allow_disabled: bool = False,
    ) -> tuple[UserContext, Any, Any]:
        context = await self._context(user_id)
        owned_id = str(context.account_id or "")
        if not owned_id or (account_id is not None and account_id != owned_id):
            raise AuthorizationError("account ownership check failed")
        row = await self._account_row(owned_id)
        if row is None or str(_row_value(row, "role", "")) != "follower":
            raise AuthorizationError("account ownership check failed")
        if str(_row_value(row, "execution_mode", "REAL") or "REAL") != "REAL":
            raise ServiceUnavailableError("REAL testnet account is required")
        if not allow_disabled and not _is_true(_row_value(row, "enabled", 0)):
            raise AuthorizationError("account is disconnected")
        owner = await self._user_by_account(owned_id)
        if owner is None or int(_row_value(owner, "telegram_user_id", -1)) != user_id:
            raise AuthorizationError("account ownership check failed")
        return context, row, owner
