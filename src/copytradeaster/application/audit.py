"""Control-plane audit boundary, safe error boundaries, and shared service helpers."""

from __future__ import annotations

import sys
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from decimal import Decimal, InvalidOperation
from functools import wraps
from typing import Any

from copytradeaster.application import models as m
from copytradeaster.application.trade_views import as_utc_datetime
from copytradeaster.domain.coercion import maybe_await
from copytradeaster.domain.models import parse_bool_flag as _is_true
from copytradeaster.logging_utils import get_logger, log_control_audit, log_onboarding_audit
from copytradeaster.onboarding.errors import OnboardingError
from copytradeaster.onboarding.models import stable_account_id

PERMISSION_TTL_SECONDS = 60
BUILDER_EXPIRY_WARNING_MS = 7 * 24 * 60 * 60 * 1000
ACTIVITY_PAGE_SIZE = 10
TRADE_PAGE_SIZE = 20
MAX_PENDING_ACCESS_REQUESTS = 50
MAX_CONFIRMATIONS_PER_USER = 5
MAX_CONFIRMATIONS_GLOBAL = 256

_MISSING = object()
_SAFE_ERRORS = (
    m.AuthorizationError,
    m.ValidationError,
    m.OnboardingApplicationError,
    m.ConfirmationExpiredError,
    m.StaleOperationError,
    m.ServiceUnavailableError,
    m.TradeUnavailableError,
    m.HistoryPageChangedError,
    m.TradeSplitError,
)
log = get_logger("copytradeaster.application.service")
_as_datetime = as_utc_datetime
_maybe_await = maybe_await


@dataclass(frozen=True, slots=True)
class _ConfirmationRecord:
    user_id: int
    action: m.ConfirmationAction
    account_id: str | None
    account_version: str | None
    expires_at: Any


def _row_value(row: Any, key: str, default: Any = None) -> Any:
    if row is None:
        return default
    if isinstance(row, Mapping):
        return row.get(key, default)
    try:
        return row[key]
    except (KeyError, IndexError, TypeError):
        return getattr(row, key, default)


def _is_false(value: Any) -> bool:
    return value is False or str(value).casefold() in {"0", "false", "no", "off"}


def _row_bool(row: Any, key: str) -> bool | None:
    val = _row_value(row, key, _MISSING)
    if val in (_MISSING, None):
        return None
    return True if _is_true(val) else False if _is_false(val) else bool(val)


def _decimal_or_none(value: Any) -> Decimal | None:
    if value in (_MISSING, None):
        return None
    try:
        return Decimal(str(value))
    except (InvalidOperation, TypeError, ValueError):
        return None


def _int_or_none(value: Any) -> int | None:
    if value in (_MISSING, None):
        return None
    try:
        return int(value)
    except (TypeError, ValueError):
        return None


def safe_boundary(unavailable_message: str) -> Callable[[Callable[..., Any]], Callable[..., Any]]:
    def decorator(method: Callable[..., Any]) -> Callable[..., Any]:
        @wraps(method)
        async def wrapped(*args: Any, **kwargs: Any) -> Any:
            try:
                return await method(*args, **kwargs)
            except _SAFE_ERRORS:
                raise
            except Exception:
                raise m.ServiceUnavailableError(unavailable_message) from None

        return wrapped

    return decorator


def onboarding_boundary(
    mode: str,
    unavailable_message: str,
    *,
    success_result: str | None = "success",
    attempt_paused: bool | None = None,
) -> Callable[[Callable[..., Any]], Callable[..., Any]]:
    def decorator(method: Callable[..., Any]) -> Callable[..., Any]:
        @wraps(method)
        async def wrapped(self: Any, user_id: Any, *args: Any, **kwargs: Any) -> Any:
            aid: Any = self._audit_account_id(user_id)
            base = dict(mode=mode, user_id=user_id, account_id=aid)
            self._audit_onboarding(event="attempt", result="started", paused=attempt_paused, **base)
            try:
                res = await method(self, user_id, *args, **kwargs)
            except OnboardingError as exc:
                err = m.OnboardingApplicationError(exc.code)
                self._audit_rejected(exc=err, **base)
                raise err from None
            except Exception as exc:
                self._audit_rejected(exc=exc, **base)
                if isinstance(exc, _SAFE_ERRORS):
                    raise
                raise m.ServiceUnavailableError(unavailable_message) from None
            if success_result is not None:
                done = {**base, "account_id": getattr(res, "account_id", aid)}
                paused = getattr(res, "paused", attempt_paused)
                self._audit_onboarding(
                    event="success", result=success_result, paused=paused, **done
                )
            return res

        return wrapped

    return decorator


@dataclass(frozen=True, slots=True)
class ControlAuditSpec:
    changed_fields: tuple[str, ...] = ()
    state: str | None = None
    extract_target_user: bool = False
    dynamic: bool = False


def _arg_or_kw(args: tuple[Any, ...], kw: dict[str, Any], name: str, idx: int) -> Any:
    val = kw.get(name)
    return args[idx] if val is None and len(args) > idx else val


_DECIDE_MAP = {
    m.AccessRequestStatus.APPROVED: (("status", "access_enabled"), "approved"),
    m.AccessRequestStatus.REJECTED: (("status",), "rejected"),
}


def _resolve_dynamic_outcome(
    action: str, svc: Any, args: tuple[Any, ...], kw: dict[str, Any], res: Any, target: int | None
) -> tuple[tuple[str, ...], str | None, int | None]:
    if action == "set_notifications":
        en = getattr(res, "enabled", None)
        return (
            ("notifications_enabled",),
            ("enabled" if en is True else "disabled" if en is False else None),
            target,
        )
    if action == "update_risk":
        vals = _arg_or_kw(args, kw, "values", 0)
        cols = ("risk_percent", "max_leverage", "max_entry_deviation_pct")
        ch = (
            tuple(c for c in cols if getattr(vals, c) is not None)
            if isinstance(vals, m.RiskUpdateInput)
            else ()
        )
        return ch, None, target
    if action == "admin_set_user_access":
        en = _arg_or_kw(args, kw, "enabled", 1)
        return (
            (("access_enabled",), ("enabled" if en else "disabled"), target)
            if isinstance(en, bool)
            else ((), None, target)
        )
    if action == "admin_decide_access":
        if not isinstance(res, m.AccessRequestDTO):
            return (), None, target
        uid = svc._numeric_id(res.user_id)
        if (pair := _DECIDE_MAP.get(res.status)) is None:
            return (), None, uid
        return (pair[0] if res.decision_changed else ()), pair[1], uid
    if action == "admin_reconcile":
        return (
            (),
            ("account" if _arg_or_kw(args, kw, "account_id", 0) is not None else "all"),
            target,
        )
    return (), None, target


_S = ControlAuditSpec
_ENTRY_STATES = {
    "pause": "paused",
    "resume": "resumed",
    "admin_pause": "paused",
    "admin_resume": "resumed",
    "confirm_resume": "resumed",
    "confirm_emergency": "emergency",
    "confirm_global_pause": "paused",
    "confirm_global_resume": "resumed",
    "confirm_global_emergency": "emergency",
}
CONTROL_AUDIT_SPECS: dict[str, ControlAuditSpec] = {
    "set_notifications": _S(dynamic=True),
    "update_risk": _S(dynamic=True),
    "admin_allow_user": _S(("access_enabled",), "enabled", extract_target_user=True),
    "admin_set_user_access": _S(extract_target_user=True, dynamic=True),
    "admin_decide_access": _S(dynamic=True),
    "admin_reconcile": _S(dynamic=True),
    "admin_emergency": _S(("allow_new_entries", "emergency_active"), "emergency"),
    "confirm_disconnect": _S(("account_enabled",), "disconnected"),
    **{k: _S(("allow_new_entries",), v) for k, v in _ENTRY_STATES.items()},
}

_AUDIT_FAILURE_MAP = (
    (m.ValidationError, "validation", "invalid_input"),
    (m.AuthorizationError, "authorization", "not_authorized"),
    (m.GlobalEmergencyActiveError, "service_unavailable", "global_emergency_active"),
    (m.GlobalPauseActiveError, "service_unavailable", "global_pause_active"),
    (m.ServiceUnavailableError, "service_unavailable", "service_unavailable"),
)


def _control_audit_boundary(action: str) -> Callable[[Callable[..., Any]], Callable[..., Any]]:
    def decorator(method: Callable[..., Any]) -> Callable[..., Any]:
        @wraps(method)
        async def wrapped(self: Any, user_id: Any, *args: Any, **kwargs: Any) -> Any:
            act = action
            if action == "confirm_action":
                try:
                    raw = getattr(_arg_or_kw(args, kwargs, "confirmation", 0), "action", None)
                except Exception:
                    raw = None
                act = self._confirmation_audit_action(raw)
            spec = CONTROL_AUDIT_SPECS.get(act)
            tid = (
                self._numeric_id(_arg_or_kw(args, kwargs, "target_user_id", 0))
                if spec and spec.extract_target_user
                else None
            )
            base = dict(
                action=act,
                user_id=user_id,
                account_id=self._audit_account_id(user_id),
                target_user_id=tid,
            )
            self._control_audit(result="attempt", **base)
            try:
                res = await method(self, user_id, *args, **kwargs)
            except Exception as exc:
                cat, code, etype = self._audit_failure(exc)
                self._control_audit(
                    result="rejected", category=cat, code=code, exception_type=etype, **base
                )
                raise
            changed, state = ((), None) if spec is None else (spec.changed_fields, spec.state)
            if spec and spec.dynamic:
                changed, state, base["target_user_id"] = _resolve_dynamic_outcome(
                    act, self, args, kwargs, res, tid
                )
            self._control_audit(result="success", changed_fields=changed, state=state, **base)
            return res

        return wrapped

    return decorator


class AuditMixin:
    @staticmethod
    def _audit_account_id(user_id: Any) -> str:
        if type(user_id) is not int or user_id <= 0:
            return "unknown"
        try:
            return stable_account_id(user_id)
        except (TypeError, ValueError):
            return "unknown"

    @staticmethod
    def _audit_failure(exc: BaseException) -> tuple[str, Any, str | None]:
        if isinstance(exc, (m.OnboardingApplicationError, OnboardingError)):
            return "validation", exc.code, None
        for exc_type, cat, code in _AUDIT_FAILURE_MAP:
            if isinstance(exc, exc_type):
                return cat, code, None
        if isinstance(exc, _SAFE_ERRORS):
            return "validation", getattr(exc, "public_code", "application_error"), None
        return "unexpected", "unexpected", type(exc).__name__

    @staticmethod
    def _audit_onboarding(*, paused: bool | None = None, **fields: Any) -> None:
        log_onboarding_audit(log, paused=paused, **fields)

    @classmethod
    def _audit_rejected(
        cls, *, mode: str, user_id: Any, account_id: Any, exc: BaseException
    ) -> None:
        cat, code, etype = cls._audit_failure(exc)
        cls._audit_onboarding(
            event="rejected",
            mode=mode,
            user_id=user_id,
            account_id=account_id,
            result="rejected",
            category=cat,
            code=code,
            exception_type=etype,
        )

    @staticmethod
    def _control_audit(**fields: Any) -> None:
        try:
            svc_mod = sys.modules.get("copytradeaster.application.service")
            getattr(svc_mod, "log_control_audit", log_control_audit)(log, **fields)
        except Exception:
            return

    @staticmethod
    def _confirmation_audit_action(value: Any) -> str:
        try:
            return f"confirm_{m.ConfirmationAction(value).value}"
        except (TypeError, ValueError):
            return "confirm_action"
