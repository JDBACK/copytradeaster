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
from copytradeaster.miniapp.transport import (
    ALLOWED_CLIENT_EVENTS,
    ALLOWED_MINIAPP_CONFIRMATION_ACTIONS,
    FORBIDDEN_MINIAPP_CONFIRMATION_ACTIONS,
    MSG_ACTION_FAILED,
    MSG_BAD_BODY,
    MSG_FORBIDDEN,
    MSG_ONBOARDING_FAILED,
    _json_dto,
    _json_error,
    authed_post,
    parse_confirmation,
    read_strict_json_object,
)

log = get_logger(__name__)
_EMPTY_KEYS: frozenset[str] = frozenset()


def build_write_handlers(
    settings: Settings,
    application: ApplicationProtocol,
) -> dict[str, Callable[[web.Request], Any]]:
    """Build all mutating and diagnostics Mini App POST handlers."""

    async def _require_empty(request: web.Request) -> web.Response | None:
        body = await read_strict_json_object(
            request,
            allowed_keys=_EMPTY_KEYS,
            allow_empty_body=True,
        )
        if body is None:
            return _json_error(400, "invalid_input", MSG_BAD_BODY)
        return None

    async def notifications_set(request: web.Request, user_id: int) -> web.Response:
        body = await read_strict_json_object(
            request,
            allowed_keys=frozenset({"enabled"}),
            allow_empty_body=False,
        )
        if body is None or "enabled" not in body:
            return _json_error(400, "invalid_input", "Некорректное значение переключателя.")
        enabled = body["enabled"]
        if not isinstance(enabled, bool):
            return _json_error(400, "invalid_input", "Некорректное значение переключателя.")
        return _json_dto(await application.set_notifications(user_id, enabled))

    async def risk_set(request: web.Request, user_id: int) -> web.Response:
        body = await read_strict_json_object(
            request,
            allowed_keys=frozenset({"risk_percent"}),
            allow_empty_body=False,
        )
        if body is None or set(body.keys()) != {"risk_percent"}:
            return _json_error(400, "invalid_input", MSG_BAD_BODY)
        raw = body.get("risk_percent")
        if isinstance(raw, bool) or not isinstance(raw, str):
            return _json_error(400, "invalid_input", "Некорректное значение риска.")
        text = raw.strip()
        if not text:
            return _json_error(400, "invalid_input", "Некорректное значение риска.")
        try:
            value = Decimal(text)
        except (InvalidOperation, ValueError, AttributeError):
            return _json_error(400, "invalid_input", "Некорректное значение риска.")
        if not value.is_finite():
            return _json_error(400, "invalid_input", "Некорректное значение риска.")
        return _json_dto(
            await application.update_risk(user_id, RiskUpdateInput(risk_percent=value))
        )

    async def pause(request: web.Request, user_id: int) -> web.Response:
        if (err := await _require_empty(request)) is not None:
            return err
        return _json_dto(await application.pause(user_id))

    async def resume(request: web.Request, user_id: int) -> web.Response:
        body = await read_strict_json_object(
            request,
            allowed_keys=frozenset({"confirmation"}),
            allow_empty_body=True,
        )
        if body is None:
            return _json_error(400, "invalid_input", MSG_BAD_BODY)
        raw_confirmation = body.get("confirmation")
        confirmation = (
            parse_confirmation(raw_confirmation) if raw_confirmation is not None else None
        )
        if raw_confirmation is not None and confirmation is None:
            return _json_error(400, "invalid_input", MSG_BAD_BODY)
        if confirmation is not None:
            if confirmation.action in FORBIDDEN_MINIAPP_CONFIRMATION_ACTIONS:
                return _json_error(403, "forbidden", MSG_FORBIDDEN)
            if confirmation.action != ConfirmationAction.RESUME:
                return _json_error(400, "invalid_input", MSG_BAD_BODY)
        return _json_dto(await application.resume(user_id, confirmation))

    async def confirmation_begin(request: web.Request, user_id: int) -> web.Response:
        body = await read_strict_json_object(
            request,
            allowed_keys=frozenset({"action"}),
            allow_empty_body=False,
        )
        if body is None or "action" not in body:
            return _json_error(400, "invalid_input", MSG_BAD_BODY)
        raw_action = body.get("action")
        try:
            action = ConfirmationAction(raw_action) if isinstance(raw_action, str) else None
        except ValueError:
            action = None
        if action is None:
            return _json_error(400, "invalid_input", MSG_BAD_BODY)
        if action in FORBIDDEN_MINIAPP_CONFIRMATION_ACTIONS:
            return _json_error(403, "forbidden", MSG_FORBIDDEN)
        if action not in ALLOWED_MINIAPP_CONFIRMATION_ACTIONS:
            return _json_error(403, "forbidden", MSG_FORBIDDEN)
        confirmation = await application.begin_confirmation(user_id, action)
        return _json_dto(confirmation)

    async def confirmation_confirm(request: web.Request, user_id: int) -> web.Response:
        body = await read_strict_json_object(
            request,
            allowed_keys=frozenset({"confirmation"}),
            allow_empty_body=False,
        )
        if body is None or "confirmation" not in body:
            return _json_error(400, "invalid_input", MSG_BAD_BODY)
        confirmation = parse_confirmation(body.get("confirmation"))
        if confirmation is None:
            return _json_error(400, "invalid_input", MSG_BAD_BODY)
        if confirmation.action not in ALLOWED_MINIAPP_CONFIRMATION_ACTIONS:
            return _json_error(403, "forbidden", MSG_FORBIDDEN)
        return _json_dto(await application.confirm_action(user_id, confirmation))

    async def client_log(request: web.Request, user_id: int) -> web.Response:
        """Diagnostics channel: requires authorized user and logs at INFO."""
        ctx = await application.authorize(user_id, user_id, "private")
        if not ctx.allowed:
            return _json_error(403, "forbidden", MSG_FORBIDDEN)
        body = await read_strict_json_object(
            request,
            allowed_keys=frozenset({"level", "event", "code", "detail"}),
            allow_empty_body=False,
        )
        if body is None:
            return _json_error(400, "invalid_input", MSG_BAD_BODY)
        raw_level = body.get("level", "info")
        raw_event = body.get("event", "unknown")
        raw_code = body.get("code")
        raw_detail = body.get("detail")
        if not isinstance(raw_level, str) or not isinstance(raw_event, str):
            return _json_error(400, "invalid_input", MSG_BAD_BODY)
        if raw_code is not None and not isinstance(raw_code, str):
            return _json_error(400, "invalid_input", MSG_BAD_BODY)
        if raw_detail is not None and not isinstance(raw_detail, str):
            return _json_error(400, "invalid_input", MSG_BAD_BODY)
        level = raw_level.strip().lower() or "info"
        if level not in {"info", "warning", "error"}:
            level = "info"
        normalized_event = raw_event.strip().lower() or "unknown"
        event = normalized_event if normalized_event in ALLOWED_CLIENT_EVENTS else "unknown"
        code_text = (raw_code or "-").strip()
        code = "".join(c for c in code_text if c.isprintable() and c not in "\r\n\t")[:50] or "-"
        detail_text = (raw_detail or "").strip()
        detail = "".join(c for c in detail_text if c.isprintable() and c not in "\r\n\t")[:100]
        log.info(
            "client_event user=%s level=%s event=%s code=%s detail=%s",
            user_id,
            level,
            event,
            code,
            detail,
        )
        return web.json_response({"ok": True})

    async def builder_prepare(request: web.Request, user_id: int) -> web.Response:
        body = await read_strict_json_object(
            request,
            allowed_keys=frozenset({"user_address"}),
            allow_empty_body=False,
        )
        if body is None or set(body.keys()) != {"user_address"}:
            return _json_error(400, "invalid_input", MSG_BAD_BODY)
        user_address = body.get("user_address")
        if not isinstance(user_address, str) or not user_address.strip():
            return _json_error(400, "invalid_input", MSG_BAD_BODY)
        return _json_dto(await application.builder_prepare(user_id, user_address.strip()))

    async def builder_submit(request: web.Request, user_id: int) -> web.Response:
        body = await read_strict_json_object(
            request,
            allowed_keys=frozenset({"pending_id", "signature"}),
            allow_empty_body=False,
        )
        if body is None or set(body.keys()) != {"pending_id", "signature"}:
            return _json_error(400, "invalid_input", MSG_BAD_BODY)
        pending_id = body.get("pending_id")
        signature = body.get("signature")
        if (
            not isinstance(pending_id, str)
            or not pending_id.strip()
            or not isinstance(signature, str)
            or not signature.strip()
        ):
            return _json_error(400, "invalid_input", MSG_BAD_BODY)
        return _json_dto(
            await application.builder_submit(user_id, pending_id.strip(), signature.strip())
        )

    async def builder_resume_attempt(request: web.Request, user_id: int) -> web.Response:
        if (err := await _require_empty(request)) is not None:
            return err
        return _json_dto(await application.builder_resume_attempt(user_id))

    async def builder_recover(request: web.Request, user_id: int) -> web.Response:
        if (err := await _require_empty(request)) is not None:
            return err
        return _json_dto(await application.miniapp_recover_runtime(user_id))

    async def builder_reauthorize_prepare(request: web.Request, user_id: int) -> web.Response:
        if (err := await _require_empty(request)) is not None:
            return err
        return _json_dto(await application.builder_reauthorize_prepare(user_id))

    async def builder_reauthorize_submit(request: web.Request, user_id: int) -> web.Response:
        body = await read_strict_json_object(
            request,
            allowed_keys=frozenset({"pending_id", "signature"}),
            allow_empty_body=False,
        )
        if body is None or set(body.keys()) != {"pending_id", "signature"}:
            return _json_error(400, "invalid_input", MSG_BAD_BODY)
        pending_id = body.get("pending_id")
        signature = body.get("signature")
        if (
            not isinstance(pending_id, str)
            or not pending_id.strip()
            or not isinstance(signature, str)
            or not signature.strip()
        ):
            return _json_error(400, "invalid_input", MSG_BAD_BODY)
        return _json_dto(
            await application.builder_reauthorize_submit(
                user_id, pending_id.strip(), signature.strip()
            )
        )

    return {
        "notifications_set": authed_post(
            settings, notifications_set, failure_message=MSG_ACTION_FAILED
        ),
        "risk_set": authed_post(settings, risk_set, failure_message=MSG_ACTION_FAILED),
        "pause": authed_post(settings, pause, failure_message=MSG_ACTION_FAILED),
        "resume": authed_post(
            settings,
            resume,
            failure_message="Возобновление не выполнено — подтвердите действие.",
        ),
        "confirmation_begin": authed_post(
            settings, confirmation_begin, failure_message=MSG_ACTION_FAILED
        ),
        "confirmation_confirm": authed_post(
            settings, confirmation_confirm, failure_message=MSG_ACTION_FAILED
        ),
        "client_log": authed_post(settings, client_log, failure_message=MSG_ACTION_FAILED),
        "builder_prepare": authed_post(
            settings, builder_prepare, failure_message=MSG_ONBOARDING_FAILED
        ),
        "builder_submit": authed_post(
            settings, builder_submit, failure_message=MSG_ONBOARDING_FAILED
        ),
        "builder_resume_attempt": authed_post(
            settings, builder_resume_attempt, failure_message=MSG_ONBOARDING_FAILED
        ),
        "builder_recover": authed_post(
            settings,
            builder_recover,
            failure_message="Восстановление запуска не выполнено — попробуйте ещё раз.",
        ),
        "builder_reauthorize_prepare": authed_post(
            settings, builder_reauthorize_prepare, failure_message=MSG_ONBOARDING_FAILED
        ),
        "builder_reauthorize_submit": authed_post(
            settings, builder_reauthorize_submit, failure_message=MSG_ONBOARDING_FAILED
        ),
    }


__all__ = ["build_write_handlers"]
