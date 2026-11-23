"""Control-plane audit boundary, dispatch specs, and shared service helpers."""

from __future__ import annotations

import inspect
import secrets
import sys
from collections.abc import Callable, Iterable, Mapping
from dataclasses import dataclass
from decimal import Decimal, InvalidOperation
from functools import wraps
from typing import Any

from copytradeaster.application.models import (
    AccessRequestDTO,
    AccessRequestStatus,
    AuthorizationError,
    ConfirmationAction,
    ConfirmationExpiredError,
    GlobalEmergencyActiveError,
    GlobalPauseActiveError,
    HistoryPageChangedError,
    OnboardingApplicationError,
    RiskUpdateInput,
    ServiceUnavailableError,
    StaleOperationError,
    TradeSplitError,
    TradeUnavailableError,
    ValidationError,
)
from copytradeaster.application.trade_views import as_utc_datetime
from copytradeaster.aster.trading_api import AsterError
from copytradeaster.logging_utils import get_logger, log_control_audit, log_onboarding_audit
from copytradeaster.onboarding.errors import OnboardingError
from copytradeaster.onboarding.models import stable_account_id

TESTNET_REST_URL = "https://fapi.asterdex-testnet.com"
TESTNET_WS_URL = "wss://fstream.asterdex-testnet.com/ws"
MAINNET_REST_URL = "https://fapi.asterdex.com"
MAINNET_WS_URL = "wss://fstream.asterdex.com/ws"

PERMISSION_TTL_SECONDS = 60
# P2.6: an Agent authorization this close to expiry needs re-approval.
# The value is backend policy — the frontend never computes it.
BUILDER_EXPIRY_WARNING_MS = 7 * 24 * 60 * 60 * 1000
TESTNET_PERMISSION_FALLBACK_TTL_SECONDS = 86_400
ACTIVITY_PAGE_SIZE = 10
TRADE_PAGE_SIZE = 20
ADMIN_PAGE_SIZE = 10
ACCESS_REQUEST_RETRY_COOLDOWN_SECONDS = 60
MAX_PENDING_ACCESS_REQUESTS = 50
# The token is embedded together with action/revision in callback_data by the
# presenter.  Keep a 16-byte ASCII budget so the longest action still remains
# comfortably below Telegram's 64-byte callback_data ceiling.
CONFIRMATION_TOKEN_MAX_BYTES = 16
MAX_CONFIRMATIONS_PER_USER = 5
MAX_CONFIRMATIONS_GLOBAL = 256

_MISSING = object()
_SAFE_ERRORS = (
    AuthorizationError,
    ValidationError,
    OnboardingApplicationError,
    ConfirmationExpiredError,
    StaleOperationError,
    ServiceUnavailableError,
    TradeUnavailableError,
    HistoryPageChangedError,
    TradeSplitError,
)
_CONNECTIVITY_ASTER_CODES = frozenset({-1000, -1006, -1007})

# Degraded reasons that describe the engine's own scheduled re-verification and
# reconnect churn rather than a fault.
ROUTINE_MAINTENANCE_REASONS = frozenset(
    {
        "periodic-snapshot",
        "master-dirty",
        "stream-connected",
        "stream-disconnected",
        "stream-reconnecting",
        "stream-startup-timeout",
        "master-changed-before-ready",
        "master-boundary-not-quiescent",
    }
)
ROUTINE_MAINTENANCE_PREFIXES = ("master-recovery:",)
ROUTINE_DEGRADED_GRACE_MS = 20_000

log = get_logger("copytradeaster.application.service")

_as_datetime = as_utc_datetime


@dataclass(frozen=True, slots=True)
class _ConfirmationRecord:
    user_id: int
    action: ConfirmationAction
    account_id: str | None
    account_version: str | None
    expires_at: Any


def _is_routine_maintenance(reason: str) -> bool:
    """True while the engine is only re-proving itself."""
    return reason in ROUTINE_MAINTENANCE_REASONS or reason.startswith(ROUTINE_MAINTENANCE_PREFIXES)


def _is_connectivity_error(exc: BaseException) -> bool:
    """Transport-classified failures only; app bugs never read as outages."""
    if isinstance(exc, (TimeoutError, ConnectionError, OSError)):
        return True
    if not isinstance(exc, AsterError):
        return False
    if exc.code in _CONNECTIVITY_ASTER_CODES:
        return True
    status = exc.http_status
    if isinstance(status, int) and not isinstance(status, bool) and status >= 500:
        return True
    message = exc.msg.lower() if isinstance(exc.msg, str) else ""
    return exc.code == 0 and ("timeout" in message or "timed out" in message)


async def _maybe_await(value: Any) -> Any:
    if inspect.isawaitable(value):
        return await value
    return value


def _row_value(row: Any, key: str, default: Any = None) -> Any:
    if row is None:
        return default
    if isinstance(row, Mapping):
        return row.get(key, default)
    try:
        return row[key]
    except (KeyError, IndexError, TypeError):
        return getattr(row, key, default)


def _is_true(value: Any) -> bool:
    return value is True or str(value).casefold() in {"1", "true", "yes", "on"}


def _is_false(value: Any) -> bool:
    return value is False or str(value).casefold() in {"0", "false", "no", "off"}


def _row_bool(row: Any, key: str) -> bool | None:
    value = _row_value(row, key, _MISSING)
    if value is _MISSING or value is None:
        return None
    if _is_true(value):
        return True
    if _is_false(value):
        return False
    return bool(value)


def _decimal_or_none(value: Any) -> Decimal | None:
    if value is None or value is _MISSING:
        return None
    try:
        return Decimal(str(value))
    except (InvalidOperation, TypeError, ValueError):
        return None


def _int_or_none(value: Any) -> int | None:
    if value is None or value is _MISSING:
        return None
    try:
        return int(value)
    except (TypeError, ValueError):
        return None


def _new_confirmation_token() -> str:
    """Generate an opaque ASCII token that fits Telegram callback data."""
    token = secrets.token_urlsafe(12)
    if (
        not isinstance(token, str)
        or not token
        or not token.isascii()
        or len(token.encode("utf-8")) > CONFIRMATION_TOKEN_MAX_BYTES
    ):
        raise ServiceUnavailableError("confirmation token budget exceeded")
    return token


def _require_successful_control(result: Any) -> Any:
    """Reject typed control reports that completed with a safety failure."""
    if result is False or getattr(result, "success", True) is False:
        raise ServiceUnavailableError("control operation was not completed")
    return result


AuditOutcomeFn = Callable[
    [Any, tuple[Any, ...], dict[str, Any], Any, int | None],
    tuple[tuple[str, ...], str | None, int | None],
]


@dataclass(frozen=True, slots=True)
class ControlAuditSpec:
    """Declarative audit-outcome specification for one public control action."""

    changed_fields: tuple[str, ...] = ()
    state: str | None = None
    extract_target_user: bool = False
    outcome: AuditOutcomeFn | None = None


def _notifications_outcome(
    _service: Any,
    _args: tuple[Any, ...],
    _kwargs: dict[str, Any],
    result: Any,
    target_user_id: int | None,
) -> tuple[tuple[str, ...], str | None, int | None]:
    enabled = getattr(result, "enabled", None)
    state = "enabled" if enabled is True else "disabled" if enabled is False else None
    return ("notifications_enabled",), state, target_user_id


def _update_risk_outcome(
    _service: Any,
    args: tuple[Any, ...],
    kwargs: dict[str, Any],
    _result: Any,
    target_user_id: int | None,
) -> tuple[tuple[str, ...], str | None, int | None]:
    values = kwargs.get("values")
    if values is None and args:
        values = args[0]
    if not isinstance(values, RiskUpdateInput):
        return (), None, target_user_id
    changed = tuple(
        field
        for field in ("risk_percent", "max_leverage", "max_entry_deviation_pct")
        if getattr(values, field) is not None
    )
    return changed, None, target_user_id


def _admin_set_access_outcome(
    _service: Any,
    args: tuple[Any, ...],
    kwargs: dict[str, Any],
    _result: Any,
    target_user_id: int | None,
) -> tuple[tuple[str, ...], str | None, int | None]:
    enabled = kwargs.get("enabled")
    if enabled is None and len(args) > 1:
        enabled = args[1]
    if isinstance(enabled, bool):
        return ("access_enabled",), ("enabled" if enabled else "disabled"), target_user_id
    return (), None, target_user_id


def _admin_decide_access_outcome(
    service: Any,
    _args: tuple[Any, ...],
    _kwargs: dict[str, Any],
    result: Any,
    target_user_id: int | None,
) -> tuple[tuple[str, ...], str | None, int | None]:
    # A request id is an operation identifier, never a user identifier.
    # Only the safe DTO returned after persistence supplies target_user_id.
    if not isinstance(result, AccessRequestDTO):
        return (), None, target_user_id
    resolved_target = service._numeric_id(result.user_id)
    if result.status is AccessRequestStatus.APPROVED:
        changed = ("status", "access_enabled") if result.decision_changed is True else ()
        return changed, "approved", resolved_target
    if result.status is AccessRequestStatus.REJECTED:
        changed = ("status",) if result.decision_changed is True else ()
        return changed, "rejected", resolved_target
    return (), None, resolved_target


def _admin_reconcile_outcome(
    _service: Any,
    args: tuple[Any, ...],
    kwargs: dict[str, Any],
    _result: Any,
    target_user_id: int | None,
) -> tuple[tuple[str, ...], str | None, int | None]:
    raw_account_id = kwargs.get("account_id")
    if raw_account_id is None and args:
        raw_account_id = args[0]
    return (), ("account" if raw_account_id is not None else "all"), target_user_id


CONTROL_AUDIT_SPECS: dict[str, ControlAuditSpec] = {
    "set_notifications": ControlAuditSpec(outcome=_notifications_outcome),
    "update_risk": ControlAuditSpec(outcome=_update_risk_outcome),
    "pause": ControlAuditSpec(changed_fields=("allow_new_entries",), state="paused"),
    "resume": ControlAuditSpec(changed_fields=("allow_new_entries",), state="resumed"),
    "admin_allow_user": ControlAuditSpec(
        changed_fields=("access_enabled",),
        state="enabled",
        extract_target_user=True,
    ),
    "admin_set_user_access": ControlAuditSpec(
        extract_target_user=True,
        outcome=_admin_set_access_outcome,
    ),
    "admin_decide_access": ControlAuditSpec(outcome=_admin_decide_access_outcome),
    "admin_reconcile": ControlAuditSpec(outcome=_admin_reconcile_outcome),
    "admin_pause": ControlAuditSpec(changed_fields=("allow_new_entries",), state="paused"),
    "admin_resume": ControlAuditSpec(changed_fields=("allow_new_entries",), state="resumed"),
    "admin_emergency": ControlAuditSpec(
        changed_fields=("allow_new_entries", "emergency_active"),
        state="emergency",
    ),
    "confirm_resume": ControlAuditSpec(changed_fields=("allow_new_entries",), state="resumed"),
    "confirm_emergency": ControlAuditSpec(changed_fields=("allow_new_entries",), state="emergency"),
    "confirm_disconnect": ControlAuditSpec(
        changed_fields=("account_enabled",),
        state="disconnected",
    ),
    "confirm_global_pause": ControlAuditSpec(changed_fields=("allow_new_entries",), state="paused"),
    "confirm_global_resume": ControlAuditSpec(
        changed_fields=("allow_new_entries",),
        state="resumed",
    ),
    "confirm_global_emergency": ControlAuditSpec(
        changed_fields=("allow_new_entries",),
        state="emergency",
    ),
}

_CONFIRMATION_AUDIT_LABELS: dict[ConfirmationAction, str] = {
    ConfirmationAction.RESUME: "confirm_resume",
    ConfirmationAction.EMERGENCY: "confirm_emergency",
    ConfirmationAction.DISCONNECT: "confirm_disconnect",
    ConfirmationAction.GLOBAL_PAUSE: "confirm_global_pause",
    ConfirmationAction.GLOBAL_RESUME: "confirm_global_resume",
    ConfirmationAction.GLOBAL_EMERGENCY: "confirm_global_emergency",
}


def _control_audit_boundary(action: str) -> Callable[[Callable[..., Any]], Callable[..., Any]]:
    """Decorate a public control boundary with safe attempt/terminal events."""

    def decorator(method: Callable[..., Any]) -> Callable[..., Any]:
        @wraps(method)
        async def wrapped(self: Any, user_id: Any, *args: Any, **kwargs: Any) -> Any:
            audit_action = action
            if action == "confirm_action":
                confirmation = kwargs.get("confirmation")
                if confirmation is None and args:
                    confirmation = args[0]
                try:
                    raw_action = getattr(confirmation, "action", None)
                except Exception:  # pragma: no cover - malformed caller object
                    raw_action = None
                audit_action = self._confirmation_audit_action(raw_action)
            spec = CONTROL_AUDIT_SPECS.get(audit_action)
            account_id = self._audit_account_id(user_id)
            target_user_id: int | None = None
            if spec is not None and spec.extract_target_user:
                raw_target = kwargs.get("target_user_id")
                if raw_target is None and args:
                    raw_target = args[0]
                target_user_id = self._numeric_id(raw_target)
            self._control_attempt(audit_action, user_id, account_id, target_user_id)
            try:
                result = await method(self, user_id, *args, **kwargs)
            except Exception as exc:
                self._control_rejected(
                    action=audit_action,
                    user_id=user_id,
                    account_id=account_id,
                    exc=exc,
                    target_user_id=target_user_id,
                )
                raise

            changed_fields: tuple[str, ...] = ()
            state: str | None = None
            if spec is not None:
                if spec.outcome is not None:
                    changed_fields, state, target_user_id = spec.outcome(
                        self, args, kwargs, result, target_user_id
                    )
                else:
                    changed_fields = spec.changed_fields
                    state = spec.state
            self._control_success(
                result,
                action=audit_action,
                user_id=user_id,
                account_id=account_id,
                target_user_id=target_user_id,
                changed_fields=changed_fields,
                state=state,
            )
            return result

        return wrapped

    return decorator


class AuditMixin:
    """Safe structured audit-log helpers for onboarding and control boundaries."""

    @staticmethod
    def _audit_account_id(user_id: Any) -> str:
        """Derive only a stable sanitized account id for an audit event."""
        if isinstance(user_id, bool) or not isinstance(user_id, int) or user_id <= 0:
            return "unknown"
        try:
            return stable_account_id(user_id)
        except (TypeError, ValueError):
            return "unknown"

    @staticmethod
    def _audit_failure(exc: BaseException) -> tuple[str, Any, str | None]:
        """Map an application failure to safe category/code/type fields."""
        if isinstance(exc, OnboardingApplicationError):
            return "validation", exc.code, None
        if isinstance(exc, OnboardingError):
            return "validation", exc.code, None
        if isinstance(exc, ValidationError):
            return "validation", "invalid_input", None
        if isinstance(exc, AuthorizationError):
            return "authorization", "not_authorized", None
        if isinstance(exc, GlobalEmergencyActiveError):
            return "service_unavailable", "global_emergency_active", None
        if isinstance(exc, GlobalPauseActiveError):
            return "service_unavailable", "global_pause_active", None
        if isinstance(exc, ServiceUnavailableError):
            return "service_unavailable", "service_unavailable", None
        if isinstance(exc, _SAFE_ERRORS):
            return "validation", getattr(exc, "public_code", "application_error"), None
        # The exception text is intentionally discarded: transport/client
        # exceptions may echo request payloads or exchange response bodies.
        return "unexpected", "unexpected", type(exc).__name__

    @classmethod
    def _audit_rejected(
        cls,
        *,
        mode: str,
        user_id: Any,
        account_id: Any,
        exc: BaseException,
    ) -> None:
        category, code, exception_type = cls._audit_failure(exc)
        log_onboarding_audit(
            log,
            event="rejected",
            mode=mode,
            user_id=user_id,
            account_id=account_id,
            result="rejected",
            paused=None,
            category=category,
            code=code,
            exception_type=exception_type,
        )

    @staticmethod
    def _control_audit(
        *,
        action: str,
        result: str,
        user_id: Any,
        account_id: Any = None,
        target_user_id: Any = None,
        changed_fields: Iterable[Any] | None = None,
        state: Any = None,
        category: Any = None,
        code: Any = None,
        exception_type: Any = None,
    ) -> None:
        """Best-effort audit seam for state-changing application actions."""
        try:
            svc_mod = sys.modules.get("copytradeaster.application.service")
            audit_fn = getattr(svc_mod, "log_control_audit", log_control_audit)
            audit_fn(
                log,
                action=action,
                result=result,
                user_id=user_id,
                account_id=account_id,
                target_user_id=target_user_id,
                changed_fields=changed_fields,
                state=state,
                category=category,
                code=code,
                exception_type=exception_type,
            )
        except Exception:
            # A diagnostic sink is never allowed to change a control result.
            return

    @classmethod
    def _control_attempt(
        cls,
        action: str,
        user_id: Any,
        account_id: Any,
        target_user_id: Any = None,
    ) -> None:
        cls._control_audit(
            action=action,
            result="attempt",
            user_id=user_id,
            account_id=account_id,
            target_user_id=target_user_id,
        )

    @classmethod
    def _control_success(
        cls,
        value: Any,
        *,
        action: str,
        user_id: Any,
        account_id: Any,
        target_user_id: Any = None,
        changed_fields: Iterable[Any] | None = None,
        state: Any = None,
    ) -> Any:
        cls._control_audit(
            action=action,
            result="success",
            user_id=user_id,
            account_id=account_id,
            target_user_id=target_user_id,
            changed_fields=changed_fields,
            state=state,
        )
        return value

    @classmethod
    def _control_rejected(
        cls,
        *,
        action: str,
        user_id: Any,
        account_id: Any,
        exc: BaseException,
        target_user_id: Any = None,
    ) -> None:
        category, code, exception_type = cls._audit_failure(exc)
        cls._control_audit(
            action=action,
            result="rejected",
            user_id=user_id,
            account_id=account_id,
            target_user_id=target_user_id,
            category=category,
            code=code,
            exception_type=exception_type,
        )

    @staticmethod
    def _confirmation_audit_action(value: Any) -> str:
        """Map confirmation actions to fixed audit labels without token data."""
        try:
            action = ConfirmationAction(value)
        except (TypeError, ValueError):
            return "confirm_action"
        return _CONFIRMATION_AUDIT_LABELS.get(action, "confirm_action")
