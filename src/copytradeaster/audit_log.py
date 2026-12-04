"""Credential-free structured onboarding and control audit loggers."""

from __future__ import annotations

import logging
from collections.abc import Iterable
from typing import Any

_CONTROL_AUDIT_ACTIONS = frozenset(
    {"set_notifications", "update_risk", "pause", "resume", "confirm_action", "confirm_resume"}
    | {"confirm_emergency", "confirm_disconnect", "confirm_global_pause", "confirm_global_resume"}
    | {"confirm_global_emergency", "admin_allow_user", "admin_set_user_access"}
    | {"admin_decide_access", "admin_reconcile", "admin_pause", "admin_resume", "admin_emergency"}
)
_CONTROL_AUDIT_RESULTS = frozenset({"attempt", "success", "rejected"})
_CONTROL_AUDIT_STATES = frozenset(
    {"enabled", "disabled", "paused", "resumed", "approved", "rejected", "reconciled"}
    | {"emergency", "disconnected", "global", "account", "all", "unknown"}
)
_CONTROL_AUDIT_CATEGORIES = frozenset(
    {"validation", "authorization", "service_unavailable", "unexpected", "unknown"}
)
_CONTROL_AUDIT_CHANGED_FIELDS = frozenset(
    {"risk_percent", "max_leverage", "max_entry_deviation_pct", "notifications_enabled"}
    | {"access_enabled", "status", "allow_new_entries", "emergency_active", "account_enabled"}
)


def _frag(value: Any, fallback: str = "unknown", limit: int = 80) -> str:
    from copytradeaster.logging_utils import safe_fragment

    if isinstance(value, int) and not isinstance(value, bool) and value <= 0:
        return fallback
    return safe_fragment(value, fallback, limit)


def _safe(value: Any, allowed: frozenset[str] | None = None) -> str:
    try:
        raw = getattr(value, "value", value) if allowed is not None else value
        text = _frag(raw, "unknown", limit=80 if allowed is not None else 64)
    except Exception:  # pragma: no cover
        return "unknown"
    return text if allowed is None or text in allowed else "unknown"


def _changed_fields(values: Any) -> str | None:
    if values is None:
        return None
    try:
        items = iter((values,) if isinstance(values, (str, bytes)) else values)
    except TypeError:
        return None
    fields: list[str] = []
    for value in items:
        cand = _frag(getattr(value, "value", value), "", limit=40)
        if cand in _CONTROL_AUDIT_CHANGED_FIELDS and cand not in fields:
            fields.append(cand)
            if len(fields) >= 8:
                break
    return ",".join(fields) if fields else None


def _emit(logger: logging.Logger, prefix: str, warn: bool, **fields: str | None) -> None:
    msg = " ".join([prefix, *(f"{k}={v}" for k, v in fields.items() if v is not None)])
    (logger.warning if warn else logger.info)(msg)


def log_onboarding_audit(
    logger: logging.Logger,
    *,
    event: str,
    mode: str,
    user_id: Any,
    account_id: Any = None,
    result: str,
    paused: bool | None,
    category: str | None = None,
    code: Any = None,
    exception_type: Any = None,
) -> None:
    """Write one credential-free onboarding audit event."""
    ev = _frag(event)
    _emit(
        logger,
        "onboarding_audit",
        ev == "rejected",
        event=ev,
        mode=_frag(mode),
        user_id=_frag(user_id),
        account_id=_frag(account_id, "unknown"),
        result=_frag(result),
        paused="unknown" if paused is None else str(bool(paused)).lower(),
        category=None if category is None else _frag(category),
        code=None if code is None else _frag(getattr(code, "value", code)),
        exception_type=None if exception_type is None else _frag(exception_type),
    )


def log_control_audit(
    logger: logging.Logger,
    *,
    action: Any,
    result: Any,
    user_id: Any,
    account_id: Any = None,
    target_user_id: Any = None,
    changed_fields: Iterable[Any] | None = None,
    state: Any = None,
    category: Any = None,
    code: Any = None,
    exception_type: Any = None,
) -> None:
    """Write one bounded control-action audit event; never raises."""
    try:
        res = _safe(result, _CONTROL_AUDIT_RESULTS)
        _emit(
            logger,
            "control_audit",
            res == "rejected",
            action=_safe(action, _CONTROL_AUDIT_ACTIONS),
            result=res,
            user_id=_safe(user_id),
            account_id=_safe(account_id),
            target_user_id=None if target_user_id is None else _safe(target_user_id),
            changed_fields=_changed_fields(changed_fields),
            state=None if state is None else _safe(state, _CONTROL_AUDIT_STATES),
            category=None if category is None else _safe(category, _CONTROL_AUDIT_CATEGORIES),
            code=None if code is None else _safe(getattr(code, "value", code)),
            exception_type=None if exception_type is None else _safe(exception_type),
        )
    except Exception:
        return
