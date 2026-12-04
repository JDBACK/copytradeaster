"""Mutating and diagnostic Mini App POST handlers."""

from __future__ import annotations

from collections.abc import Callable
from decimal import Decimal, InvalidOperation
from typing import Any

from aiohttp import web

from copytradeaster.application.models import (
    ApplicationProtocol,
    ConfirmationAction,
    RiskUpdateInput,
)
from copytradeaster.config import Settings
from copytradeaster.logging_utils import get_logger
from copytradeaster.miniapp import transport as _tr

log = get_logger(__name__)
_CLIENT_LOG_KEYS = frozenset({"level", "event", "code", "detail"})
_ALLOWED_EVENTS = frozenset(
    {
        "wallet_connect_failed",
        "prepare_failed",
        "sign_failed",
        "submit_failed",
        "reauthorize_prepare_failed",
        "reauthorize_submit_failed",
        "attempt_recovery_failed",
        "unknown",
    }
)
_ALLOWED_ACTIONS = frozenset({ConfirmationAction.RESUME, ConfirmationAction.DISCONNECT})


def _clean(raw: str | None, limit: int, default: str = "") -> str:
    s = "".join(c for c in (raw or default).strip() if c.isprintable() and c not in "\r\n\t")
    return s[:limit] or default


def _forbidden() -> web.Response:
    return _tr._json_error(403, "forbidden", _tr.MSG_FORBIDDEN)


def build_write_handlers(
    settings: Settings, application: ApplicationProtocol
) -> dict[str, Callable[[web.Request], Any]]:
    """Build all mutating and diagnostics Mini App POST handlers."""

    async def notifications_set(body: dict[str, Any], uid: int) -> web.Response:
        if not isinstance(enabled := body.get("enabled"), bool):
            return _tr.bad_input("Некорректное значение переключателя.")
        return _tr._json_dto(await application.set_notifications(uid, enabled))

    async def risk_set(body: dict[str, Any], uid: int) -> web.Response:
        if set(body) != {"risk_percent"}:
            return _tr.bad_input()
        raw = body.get("risk_percent")
        try:
            if (
                not isinstance(raw, str)
                or not (t := raw.strip())
                or not (val := Decimal(t)).is_finite()
            ):
                raise ValueError
        except (InvalidOperation, ValueError):
            return _tr.bad_input("Некорректное значение риска.")
        return _tr._json_dto(await application.update_risk(uid, RiskUpdateInput(risk_percent=val)))

    async def resume(body: dict[str, Any], uid: int) -> web.Response:
        raw = body.get("confirmation")
        conf = _tr.parse_confirmation(raw) if raw is not None else None
        if raw is not None and conf is None:
            return _tr.bad_input()
        if conf is not None:
            if conf.action not in _ALLOWED_ACTIONS:
                return _forbidden()
            if conf.action != ConfirmationAction.RESUME:
                return _tr.bad_input()
        return _tr._json_dto(await application.resume(uid, conf))

    async def confirmation_begin(body: dict[str, Any], uid: int) -> web.Response:
        try:
            action = ConfirmationAction(raw) if isinstance(raw := body.get("action"), str) else None
        except ValueError:
            action = None
        if action is None:
            return _tr.bad_input()
        if action not in _ALLOWED_ACTIONS:
            return _forbidden()
        return _tr._json_dto(await application.begin_confirmation(uid, action))

    async def confirmation_confirm(body: dict[str, Any], uid: int) -> web.Response:
        if (conf := _tr.parse_confirmation(body.get("confirmation"))) is None:
            return _tr.bad_input()
        if conf.action not in _ALLOWED_ACTIONS:
            return _forbidden()
        return _tr._json_dto(await application.confirm_action(uid, conf))

    async def client_log(request: web.Request, uid: int) -> web.Response:
        if not (await application.authorize(uid, uid, "private")).allowed:
            return _forbidden()
        if (
            body := await _tr.read_strict_json_object(request, allowed_keys=_CLIENT_LOG_KEYS)
        ) is None:
            return _tr.bad_input()
        lv, ev = body.get("level", "info"), body.get("event", "unknown")
        cd, dt = body.get("code"), body.get("detail")
        if not (isinstance(lv, str) and isinstance(ev, str)) or any(
            v is not None and not isinstance(v, str) for v in (cd, dt)
        ):
            return _tr.bad_input()
        l_s, e_s = lv.strip().lower(), ev.strip().lower()
        log.info(
            "client_event user=%s level=%s event=%s code=%s detail=%s",
            uid,
            l_s if l_s in {"info", "warning", "error"} else "info",
            e_s if e_s in _ALLOWED_EVENTS else "unknown",
            _clean(cd, 50, "-"),
            _clean(dt, 100),
        )
        return web.json_response({"ok": True})

    async def builder_prepare(body: dict[str, Any], uid: int) -> web.Response:
        addr = body.get("user_address")
        if set(body) != {"user_address"} or not isinstance(addr, str) or not addr.strip():
            return _tr.bad_input()
        return _tr._json_dto(await application.builder_prepare(uid, addr.strip()))

    def jp(key: str, fn: Any, msg: str = _tr.MSG_ACTION_FAILED, **kw: Any) -> Any:
        return _tr.json_post(settings, frozenset({key}), fn, failure_message=msg, **kw)

    def ep(method: str, msg: str = _tr.MSG_ONBOARDING_FAILED) -> Any:
        return _tr.empty_post(settings, application, method, failure_message=msg)

    res_msg = "Возобновление не выполнено — подтвердите действие."
    rec_msg = "Восстановление запуска не выполнено — попробуйте ещё раз."
    return {
        "notifications_set": jp(
            "enabled", notifications_set, bad_body_message="Некорректное значение переключателя."
        ),
        "risk_set": jp("risk_percent", risk_set),
        "pause": ep("pause", _tr.MSG_ACTION_FAILED),
        "resume": jp("confirmation", resume, res_msg, allow_empty=True),
        "confirmation_begin": jp("action", confirmation_begin),
        "confirmation_confirm": jp("confirmation", confirmation_confirm),
        "client_log": _tr.authed_post(settings, client_log, failure_message=_tr.MSG_ACTION_FAILED),
        "builder_prepare": jp("user_address", builder_prepare, _tr.MSG_ONBOARDING_FAILED),
        "builder_submit": _tr.builder_submit_post(settings, application, "builder_submit"),
        "builder_resume_attempt": ep("builder_resume_attempt"),
        "builder_recover": ep("miniapp_recover_runtime", rec_msg),
        "builder_reauthorize_prepare": ep("builder_reauthorize_prepare"),
        "builder_reauthorize_submit": _tr.builder_submit_post(
            settings, application, "builder_reauthorize_submit"
        ),
    }
