"""Mini App HTTP transport helpers, auth boundary, and strict request parsers."""

from __future__ import annotations

import hmac
import json
import time
from collections.abc import Awaitable, Callable, Sequence
from dataclasses import asdict
from datetime import datetime
from decimal import Decimal
from enum import Enum
from typing import Any
from urllib.parse import parse_qsl, urlsplit

from aiogram.utils.web_app import safe_parse_webapp_init_data
from aiohttp import web

from copytradeaster.application import models as _app
from copytradeaster.config import Settings
from copytradeaster.miniapp import security as _sec
from copytradeaster.onboarding.errors import OnboardingErrorCode

RateLimitConfig, MiniAppRateLimiter = _sec.RateLimitConfig, _sec.MiniAppRateLimiter
client_ip, host_matches_allowlist = _sec.client_ip, _sec.host_matches_allowlist
is_loopback_host = _sec.is_loopback_host

MAX_BODY_BYTES, MAX_INIT_DATA_BYTES = 64 * 1024, 8192
INIT_DATA_HEADER, DEV_USER_HEADER = "X-Telegram-Init-Data", "X-Dev-User-Id"
TESTNET_REST_HOST = "fapi.asterdex-testnet.com"

MSG_INVALID_SESSION = "Сессия Telegram недействительна — откройте мини-ап из чата с ботом."
MSG_BAD_BODY = "Некорректный формат запроса."
MSG_UNAVAILABLE = "Сервис временно недоступен, попробуйте позже."
MSG_ACTION_FAILED = "Действие не выполнено, попробуйте ещё раз."
MSG_ONBOARDING_FAILED = "Подключение не завершено — следуйте подсказке."
MSG_FORBIDDEN = "Операция недоступна в мини-приложении."
MSG_RATE_LIMITED = "Слишком много запросов, попробуйте немного позже."

_EMPTY_KEYS: frozenset[str] = frozenset()
_SUBMIT_KEYS: frozenset[str] = frozenset({"pending_id", "signature"})
_CONFIRM_KEYS = frozenset({"token", "action", "account_id", "expires_at", "resume_context"})
_ERROR_STATUS_MAP: tuple[tuple[Any, int], ...] = (
    (_app.ConfirmationExpiredError, 409),
    (_app.AuthorizationError, 403),
    ((_app.ServiceUnavailableError, _app.NotReadyError), 503),
    (_app.ApplicationError, 400),
)
_IDENTITY_KEY: web.RequestKey[bool] = web.RequestKey("miniapp_identity_resolved", bool)
_USER_ID_KEY: web.RequestKey[int | None] = web.RequestKey("miniapp_user_id", object)
_Handler = Callable[[web.Request], Awaitable[web.Response]]


def _json_default(v: Any) -> Any:
    if isinstance(v, Decimal):
        return format(v, "f")
    if isinstance(v, datetime):
        return v.isoformat()
    if isinstance(v, Enum):
        return v.value
    raise TypeError(f"unserializable DTO value: {type(v).__name__}")


def _json_dumps(value: Any) -> str:
    return json.dumps(value, ensure_ascii=False, default=_json_default)


def _json_dto(value: Any) -> web.Response:
    return web.json_response(asdict(value), dumps=_json_dumps)


def _json_error(
    status: int, code: str, msg: str, *, headers: dict[str, str] | None = None
) -> web.Response:
    return web.json_response({"error": code, "message": msg}, status=status, headers=headers)


def bad_input(message: str = MSG_BAD_BODY) -> web.Response:
    return _json_error(400, "invalid_input", message)


def _rate_limited(retry: int) -> web.Response:
    return _json_error(429, "rate_limited", MSG_RATE_LIMITED, headers={"Retry-After": str(retry)})


def _reject_const(token: str) -> Any:
    raise ValueError(token)


def resolve_identity(request: web.Request, cfg: Settings) -> int | None:
    """Resolve server-derived user id, or None for any untrusted input."""
    if request.get(_IDENTITY_KEY) is True:
        return request.get(_USER_ID_KEY)
    uid: int | None = None
    bind = (cfg.miniapp_bind_host or "").strip().lower()
    dev = request.headers.get(DEV_USER_HEADER, "").strip()
    if (
        cfg.miniapp_dev_unsigned
        and cfg.miniapp_dev_user_id is not None
        and cfg.is_testnet
        and not cfg.allow_mainnet
        and (urlsplit(cfg.rest_base_url).hostname or "").lower() == TESTNET_REST_HOST
        and not cfg.miniapp_public_url
        and bind in {"127.0.0.1", "::1", "localhost"}
        and request.remote in _sec.LOOPBACK_REMOTES
        and not _sec.has_proxy_headers(request)
        and is_loopback_host(request.host)
        and dev
        and hmac.compare_digest(dev, str(cfg.miniapp_dev_user_id))
    ):
        uid = cfg.miniapp_dev_user_id
    elif (raw := request.headers.get(INIT_DATA_HEADER, "")) and len(raw) <= MAX_INIT_DATA_BYTES:
        try:
            pairs = parse_qsl(raw, keep_blank_values=True, strict_parsing=True)
            parsed = (
                safe_parse_webapp_init_data(cfg.telegram_token_value(), raw)
                if len(pairs) == len({k for k, _ in pairs})
                else None
            )
        except ValueError:
            parsed = None
        if (
            parsed
            and (u := parsed.user)
            and int(u.id) > 0
            and not bool(getattr(u, "is_bot", False))
        ):
            ad, now_s = getattr(parsed, "auth_date", None), int(time.time())
            ts = (
                int(ad.timestamp())
                if isinstance(ad, datetime)
                else (ad if type(ad) is int else None)
            )
            if ts is not None and not (now_s + 60 < ts or now_s - ts > cfg.miniapp_init_data_ttl_s):
                uid = int(u.id)
    request[_IDENTITY_KEY], request[_USER_ID_KEY] = True, uid
    return uid


async def read_strict_json_object(
    request: web.Request, *, allowed_keys: frozenset[str], allow_empty_body: bool = False
) -> dict[str, Any] | None:
    """Parse a strict JSON object rejecting malformed JSON, non-dicts, and unknown keys."""
    try:
        raw_bytes = await request.read()
    except Exception:
        return None
    if not raw_bytes or not raw_bytes.strip():
        return {} if allow_empty_body else None
    try:
        decoded = json.loads(raw_bytes.decode("utf-8"), parse_constant=_reject_const)
    except (UnicodeDecodeError, ValueError, TypeError):
        return None
    return decoded if isinstance(decoded, dict) and not (set(decoded) - allowed_keys) else None


def parse_fields(
    body: dict[str, Any], specs: Sequence[tuple[str, str, str, Any, bool]]
) -> tuple[dict[str, Any], web.Response | None]:
    out: dict[str, Any] = {}
    for key, kind, msg, default, allow_none in specs:
        if (raw := body.get(key, default)) is None:
            if not allow_none:
                return {}, bad_input(msg)
            out[key] = None
            continue
        is_int = isinstance(raw, int) and not isinstance(raw, bool)
        if kind == "str":
            val: Any = raw if isinstance(raw, str) and raw else None
        elif kind == "int":
            val = raw if is_int else None
        elif kind == "feed_cursor" and isinstance(raw, str) and raw.startswith("v1:"):
            val = raw
        else:
            ok_str = isinstance(raw, str) and raw.isascii() and raw.isdigit()
            val = int(raw) if ok_str else (raw if is_int else None)
        if val is None:
            return {}, bad_input(msg)
        out[key] = val
    return out, None


def parse_confirmation(raw: Any) -> _app.Confirmation | None:
    if not isinstance(raw, dict) or (set(raw) - _CONFIRM_KEYS):
        return None
    tok, act, aid, raw_exp = (
        raw.get("token"),
        raw.get("action"),
        raw.get("account_id"),
        raw.get("expires_at"),
    )
    if not (isinstance(tok, str) and tok and isinstance(act, str)) or (
        aid is not None and not isinstance(aid, str)
    ):
        return None
    if raw_exp is not None and not (isinstance(raw_exp, str) and raw_exp):
        return None
    try:
        exp = datetime.fromisoformat(raw_exp) if raw_exp is not None else None
        return _app.Confirmation(
            token=tok, action=_app.ConfirmationAction(act), account_id=aid, expires_at=exp
        )
    except ValueError:
        return None


def authed_post(
    cfg: Settings,
    fn: Callable[[web.Request, int], Awaitable[web.Response]],
    *,
    failure_message: str = MSG_UNAVAILABLE,
) -> _Handler:
    """Wrap an authenticated Mini App POST handler with identity and error mapping."""

    async def wrapped(request: web.Request) -> web.Response:
        if (uid := resolve_identity(request, cfg)) is None:
            return _json_error(401, "invalid_session", MSG_INVALID_SESSION)
        try:
            return await fn(request, uid)
        except Exception as exc:
            status = next((st for k, st in _ERROR_STATUS_MAP if isinstance(exc, k)), 503)
            raw_code = getattr(exc, "code", None)
            code = (
                raw_code.value
                if isinstance(raw_code, OnboardingErrorCode)
                else str(getattr(exc, "public_code", None) or "service_unavailable")
            )
            return _json_error(status, code, failure_message)

    return wrapped


def json_post(
    cfg: Settings,
    allowed_keys: frozenset[str],
    fn: Callable[[dict[str, Any], int], Awaitable[web.Response]],
    *,
    allow_empty: bool = False,
    failure_message: str = MSG_UNAVAILABLE,
    bad_body_message: str = MSG_BAD_BODY,
) -> _Handler:
    async def wrapped(request: web.Request, uid: int) -> web.Response:
        body = await read_strict_json_object(
            request, allowed_keys=allowed_keys, allow_empty_body=allow_empty
        )
        return bad_input(bad_body_message) if body is None else await fn(body, uid)

    return authed_post(cfg, wrapped, failure_message=failure_message)


def empty_post(
    cfg: Settings, app: Any, method: str, *, failure_message: str = MSG_UNAVAILABLE
) -> _Handler:
    async def handler(_body: dict[str, Any], uid: int) -> web.Response:
        return _json_dto(await getattr(app, method)(uid))

    return json_post(cfg, _EMPTY_KEYS, handler, allow_empty=True, failure_message=failure_message)


def refresh_post(cfg: Settings, limiter: MiniAppRateLimiter, app: Any, method: str) -> _Handler:
    async def handler(request: web.Request, uid: int) -> web.Response:
        body = await read_strict_json_object(
            request, allowed_keys=frozenset({"refresh"}), allow_empty_body=True
        )
        if body is None or not isinstance(refresh := body.get("refresh", False), bool):
            return bad_input()
        if refresh and (retry := limiter.check_refresh(uid, request.path)) is not None:
            return _rate_limited(retry)
        return _json_dto(await getattr(app, method)(uid, refresh=refresh))

    return authed_post(cfg, handler)


def builder_submit_post(cfg: Settings, app: Any, method: str) -> _Handler:
    async def handler(body: dict[str, Any], uid: int) -> web.Response:
        pid, sig = body.get("pending_id"), body.get("signature")
        if set(body) != _SUBMIT_KEYS or not (
            isinstance(pid, str) and pid.strip() and isinstance(sig, str) and sig.strip()
        ):
            return bad_input()
        return _json_dto(await getattr(app, method)(uid, pid.strip(), sig.strip()))

    return json_post(cfg, _SUBMIT_KEYS, handler, failure_message=MSG_ONBOARDING_FAILED)


def create_rate_limit_middleware(cfg: Settings, limiter: MiniAppRateLimiter) -> Any:
    @web.middleware
    async def rate_limit(request: web.Request, handler: Any) -> web.StreamResponse:
        if not (path := request.path).startswith("/miniapp/api/"):
            return await handler(request)
        uid = None if path == "/miniapp/api/live" else resolve_identity(request, cfg)
        retry = limiter.check_request(path=path, user_id=uid, ip=client_ip(request, cfg))
        return _rate_limited(retry) if retry is not None else await handler(request)

    return rate_limit
