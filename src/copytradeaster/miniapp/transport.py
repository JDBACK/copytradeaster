"""Mini App HTTP transport helpers, auth boundary, headers, and rate limits."""

from __future__ import annotations

import hmac
import json
import math
import time
from collections import OrderedDict
from collections.abc import Awaitable, Callable
from dataclasses import asdict, dataclass
from datetime import datetime
from decimal import Decimal
from enum import Enum
from pathlib import PurePosixPath
from typing import Any
from urllib.parse import parse_qsl, unquote, urlsplit

from aiogram.utils.web_app import safe_parse_webapp_init_data
from aiohttp import web

from copytradeaster.application.models import (
    ApplicationError,
    AuthorizationError,
    Confirmation,
    ConfirmationAction,
    ConfirmationExpiredError,
    NotReadyError,
    ServiceUnavailableError,
)
from copytradeaster.config import Settings
from copytradeaster.onboarding.errors import OnboardingErrorCode

MAX_BODY_BYTES = 64 * 1024
MAX_INIT_DATA_BYTES = 8192
INIT_DATA_HEADER = "X-Telegram-Init-Data"
DEV_USER_HEADER = "X-Dev-User-Id"
TESTNET_REST_HOST = "fapi.asterdex-testnet.com"
LOOPBACK_REMOTES = frozenset({"127.0.0.1", "::1"})
LOOPBACK_HOSTS = frozenset({"127.0.0.1", "localhost", "::1", "[::1]"})
PROXY_HEADERS = (
    "X-Forwarded-For",
    "CF-Connecting-IP",
    "Forwarded",
    "X-Real-IP",
    "CF-Ray",
)

ALLOWED_CLIENT_EVENTS = frozenset(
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

ALLOWED_MINIAPP_CONFIRMATION_ACTIONS = frozenset(
    {
        ConfirmationAction.RESUME,
        ConfirmationAction.DISCONNECT,
    }
)
FORBIDDEN_MINIAPP_CONFIRMATION_ACTIONS = frozenset(
    {
        ConfirmationAction.EMERGENCY,
        ConfirmationAction.GLOBAL_PAUSE,
        ConfirmationAction.GLOBAL_RESUME,
        ConfirmationAction.GLOBAL_EMERGENCY,
    }
)
CONFIRMATION_OBJECT_KEYS = frozenset(
    {"token", "action", "account_id", "expires_at", "resume_context"}
)

MUTATION_PATHS = frozenset(
    {
        "/miniapp/api/live-ticket",
        "/miniapp/api/notifications/enabled",
        "/miniapp/api/risk/percent",
        "/miniapp/api/pause",
        "/miniapp/api/resume",
        "/miniapp/api/confirmation/begin",
        "/miniapp/api/confirmation/confirm",
        "/miniapp/api/builder/prepare",
        "/miniapp/api/builder/submit",
        "/miniapp/api/builder/resume-attempt",
        "/miniapp/api/builder/recover",
        "/miniapp/api/builder/reauthorize-prepare",
        "/miniapp/api/builder/reauthorize-submit",
    }
)

PERMISSIONS_POLICY = "camera=(), microphone=(), geolocation=(), payment=(), usb=()"
MINIAPP_HTML_CSP = (
    "default-src 'self'; "
    "script-src 'self' https://telegram.org; "
    "style-src 'self' 'unsafe-inline'; "
    "img-src 'self' data: https:; "
    "connect-src 'self' wss: "
    "https://*.walletconnect.com https://*.walletconnect.org "
    "wss://*.walletconnect.com wss://*.walletconnect.org "
    "https://*.web3modal.org https://*.reown.com; "
    "frame-src https://verify.walletconnect.com https://verify.walletconnect.org "
    "https://secure.walletconnect.com https://secure.walletconnect.org; "
    "frame-ancestors https://web.telegram.org https://webk.telegram.org "
    "https://webz.telegram.org https://*.telegram.org; "
    "base-uri 'none'; form-action 'none'; object-src 'none'"
)

MSG_INVALID_SESSION = "Сессия Telegram недействительна — откройте мини-ап из чата с ботом."
MSG_BAD_BODY = "Некорректный формат запроса."
MSG_UNAVAILABLE = "Сервис временно недоступен, попробуйте позже."
MSG_ACTION_FAILED = "Действие не выполнено, попробуйте ещё раз."
MSG_ONBOARDING_FAILED = "Подключение не завершено — следуйте подсказке."
MSG_FORBIDDEN = "Операция недоступна в мини-приложении."
MSG_RATE_LIMITED = "Слишком много запросов, попробуйте немного позже."


def _json_default(value: Any) -> Any:
    if isinstance(value, Decimal):
        return format(value, "f")
    if isinstance(value, datetime):
        return value.isoformat()
    if isinstance(value, Enum):
        return value.value
    raise TypeError(f"unserializable DTO value: {type(value).__name__}")


def _json_dumps(value: Any) -> str:
    return json.dumps(value, ensure_ascii=False, default=_json_default)


def _json_dto(value: Any) -> web.Response:
    """Serialize a transport-neutral dataclass DTO to a JSON response."""
    return web.json_response(asdict(value), dumps=_json_dumps)


def _json_error(
    status: int,
    code: str,
    message: str,
    *,
    headers: dict[str, str] | None = None,
) -> web.Response:
    return web.json_response(
        {"error": code, "message": message},
        status=status,
        headers=headers,
    )


def _unauthorized() -> web.Response:
    return _json_error(401, "invalid_session", MSG_INVALID_SESSION)


def _error_code(exc: BaseException) -> str:
    """Typed public code: onboarding enum codes win over the generic class tag."""
    code = getattr(exc, "code", None)
    if isinstance(code, OnboardingErrorCode):
        return code.value
    return str(getattr(exc, "public_code", None) or "service_unavailable")


def _error_status(exc: BaseException) -> int:
    if isinstance(exc, ConfirmationExpiredError):
        return 409
    if isinstance(exc, AuthorizationError):
        return 403
    if isinstance(exc, (ServiceUnavailableError, NotReadyError)):
        return 503
    if isinstance(exc, ApplicationError):
        return 400
    return 503


def _failure(exc: Exception, message: str) -> web.Response:
    return _json_error(_error_status(exc), _error_code(exc), message)


def has_proxy_headers(request: web.Request) -> bool:
    return any(header in request.headers for header in PROXY_HEADERS)


def _parse_port(port_str: str) -> int | None:
    if not port_str or not port_str.isascii() or not port_str.isdigit():
        return None
    if len(port_str) > 5 or (len(port_str) > 1 and port_str.startswith("0")):
        return None
    port = int(port_str)
    return port if 1 <= port <= 65535 else None


def _parse_host_header(host_header: str) -> tuple[str, int | None] | None:
    """Parse an RFC 9110 Host header strictly into ``(host_lower, port_or_None)``."""
    raw = (host_header or "").strip().lower()
    if not raw or any(ch.isspace() or ch in "/\\@" for ch in raw):
        return None
    if raw.startswith("["):
        end = raw.find("]")
        if end <= 1:
            return None
        inner = raw[1:end]
        if not all(ch in "0123456789abcdef:." for ch in inner):
            return None
        host = raw[: end + 1]
        rest = raw[end + 1 :]
        if not rest:
            return host, None
        if not rest.startswith(":"):
            return None
        port = _parse_port(rest[1:])
        return (host, port) if port is not None else None
    if ":" in raw:
        if raw.count(":") != 1:
            return None
        host, _, port_str = raw.partition(":")
        if not host:
            return None
        port = _parse_port(port_str)
        return (host, port) if port is not None else None
    return raw, None


def is_loopback_host(host_header: str) -> bool:
    parsed = _parse_host_header(host_header)
    return parsed is not None and parsed[0] in LOOPBACK_HOSTS


def normalize_origin(origin: str) -> str | None:
    raw = (origin or "").strip()
    if not raw:
        return None
    parsed = urlsplit(raw)
    scheme = parsed.scheme.lower()
    if scheme not in {"http", "https"} or not parsed.hostname:
        return None
    if parsed.path not in {"", "/"} or parsed.query or parsed.fragment:
        return None
    hostname = parsed.hostname.lower()
    try:
        port = parsed.port
    except ValueError:
        return None
    if ":" in hostname and not hostname.startswith("["):
        hostname = f"[{hostname}]"
    if (scheme == "https" and port == 443) or (scheme == "http" and port == 80) or port is None:
        return f"{scheme}://{hostname}"
    return f"{scheme}://{hostname}:{port}"


def host_matches_allowlist(host_header: str, settings: Settings) -> bool:
    """Allow loopback hosts, configured bind host, or configured public host."""
    parsed_host = _parse_host_header(host_header)
    if parsed_host is None:
        return False
    hostname, port = parsed_host
    if hostname in LOOPBACK_HOSTS:
        return True
    bind_host = (settings.miniapp_bind_host or "").strip().lower()
    if bind_host and bind_host not in {"0.0.0.0", "::"}:
        bind_norm = (
            f"[{bind_host}]" if ":" in bind_host and not bind_host.startswith("[") else bind_host
        )
        if hostname == bind_norm:
            return True
    if settings.miniapp_public_url:
        parsed = urlsplit(settings.miniapp_public_url)
        pub_host = (parsed.hostname or "").lower()
        if pub_host:
            if ":" in pub_host:
                pub_host = f"[{pub_host}]"
            if hostname == pub_host:
                if parsed.port is None:
                    return port in {None, 80, 443}
                return port == parsed.port
    return False


def client_ip(request: web.Request, settings: Settings) -> str:
    """Resolve client IP trusting Cloudflare/XFF only from loopback behind public URL."""
    remote = request.remote or "unknown"
    if remote in LOOPBACK_REMOTES and bool(settings.miniapp_public_url):
        cf_ip = request.headers.get("CF-Connecting-IP", "").strip()
        if cf_ip:
            return cf_ip[:64]
        xff = request.headers.get("X-Forwarded-For", "").strip()
        if xff:
            first = xff.split(",", 1)[0].strip()
            if first:
                return first[:64]
    return remote


def _dev_mode_allowed(settings: Settings) -> bool:
    """Unsigned dev auth is strictly loopback-local testnet without a public URL."""
    host = (urlsplit(settings.rest_base_url).hostname or "").lower()
    bind_host = (settings.miniapp_bind_host or "").strip().lower()
    return (
        settings.miniapp_dev_unsigned
        and settings.miniapp_dev_user_id is not None
        and settings.is_testnet
        and not settings.allow_mainnet
        and host == TESTNET_REST_HOST
        and not settings.miniapp_public_url
        and bind_host in {"127.0.0.1", "::1", "localhost"}
    )


def _dev_identity_matches(request: web.Request, settings: Settings) -> int | None:
    if not _dev_mode_allowed(settings) or settings.miniapp_dev_user_id is None:
        return None
    if request.remote not in LOOPBACK_REMOTES:
        return None
    if has_proxy_headers(request):
        return None
    if not is_loopback_host(request.host):
        return None
    dev_user = request.headers.get(DEV_USER_HEADER, "").strip()
    expected = str(settings.miniapp_dev_user_id)
    if dev_user and hmac.compare_digest(dev_user, expected):
        return settings.miniapp_dev_user_id
    return None


_IDENTITY_RESOLVED_KEY: web.RequestKey[bool] = web.RequestKey("miniapp_identity_resolved", bool)
_USER_ID_KEY: web.RequestKey[int | None] = web.RequestKey("miniapp_user_id", object)


def resolve_identity(request: web.Request, settings: Settings) -> int | None:
    """Resolve server-derived user id, or None for any untrusted input."""
    if request.get(_IDENTITY_RESOLVED_KEY) is True:
        return request.get(_USER_ID_KEY)

    user_id = _resolve_identity_uncached(request, settings)
    request[_IDENTITY_RESOLVED_KEY] = True
    request[_USER_ID_KEY] = user_id
    return user_id


def _resolve_identity_uncached(request: web.Request, settings: Settings) -> int | None:
    dev_user = _dev_identity_matches(request, settings)
    if dev_user is not None:
        return dev_user

    init_data = request.headers.get(INIT_DATA_HEADER, "")
    if not init_data or len(init_data) > MAX_INIT_DATA_BYTES:
        return None
    try:
        pairs = parse_qsl(init_data, keep_blank_values=True, strict_parsing=True)
    except ValueError:
        return None
    keys = [key for key, _ in pairs]
    if len(keys) != len(set(keys)):
        return None
    try:
        parsed = safe_parse_webapp_init_data(settings.telegram_token_value(), init_data)
    except ValueError:
        return None
    if parsed is None or parsed.user is None:
        return None
    if int(parsed.user.id) <= 0 or bool(getattr(parsed.user, "is_bot", False)):
        return None
    auth_date = getattr(parsed, "auth_date", None)
    if isinstance(auth_date, datetime):
        auth_ts = int(auth_date.timestamp())
    elif isinstance(auth_date, int) and not isinstance(auth_date, bool):
        auth_ts = auth_date
    else:
        return None
    now_s = int(time.time())
    if now_s + 60 < auth_ts or now_s - auth_ts > settings.miniapp_init_data_ttl_s:
        return None
    return int(parsed.user.id)


def _reject_json_constant(token: str) -> Any:
    raise ValueError(f"invalid JSON constant: {token}")


async def read_strict_json_object(
    request: web.Request,
    *,
    allowed_keys: frozenset[str],
    allow_empty_body: bool = False,
) -> dict[str, Any] | None:
    """Parse a strict JSON object rejecting malformed JSON, non-dicts, and unknown keys."""
    try:
        raw_bytes = await request.read()
    except Exception:  # noqa: BLE001 - body read failure is 400
        return None
    if not raw_bytes or not raw_bytes.strip():
        return {} if allow_empty_body else None
    try:
        decoded = json.loads(
            raw_bytes.decode("utf-8"),
            parse_constant=_reject_json_constant,
        )
    except (UnicodeDecodeError, ValueError, TypeError):
        return None
    if not isinstance(decoded, dict):
        return None
    if set(decoded.keys()) - allowed_keys:
        return None
    return decoded


async def parse_refresh_body(request: web.Request) -> bool | None:
    """Strict JSON-only ``{refresh?: bool}`` parser; no query-param fallback."""
    body = await read_strict_json_object(
        request,
        allowed_keys=frozenset({"refresh"}),
        allow_empty_body=True,
    )
    if body is None:
        return None
    if "refresh" not in body:
        return False
    refresh = body["refresh"]
    return refresh if isinstance(refresh, bool) else None


def parse_cursor_str(raw: Any) -> str | None:
    if raw is None:
        return None
    return raw if isinstance(raw, str) and raw else None


def parse_cursor_int(raw: Any) -> int | None:
    if raw is None:
        return None
    if isinstance(raw, str) and raw.isdigit():
        return int(raw)
    if isinstance(raw, bool) or not isinstance(raw, int):
        return None
    return raw


def parse_page_limit(raw: Any) -> int | None:
    if raw is None:
        return None
    if isinstance(raw, bool) or not isinstance(raw, int):
        return None
    return raw


def parse_confirmation(raw: Any) -> Confirmation | None:
    if not isinstance(raw, dict):
        return None
    if set(raw.keys()) - CONFIRMATION_OBJECT_KEYS:
        return None
    token = raw.get("token")
    action = raw.get("action")
    if not isinstance(token, str) or not token or not isinstance(action, str):
        return None
    try:
        parsed_action = ConfirmationAction(action)
    except ValueError:
        return None
    expires_at: datetime | None = None
    raw_expires = raw.get("expires_at")
    if raw_expires is not None:
        if not isinstance(raw_expires, str) or not raw_expires:
            return None
        try:
            expires_at = datetime.fromisoformat(raw_expires)
        except ValueError:
            return None
    account_id = raw.get("account_id")
    if account_id is not None and not isinstance(account_id, str):
        return None
    return Confirmation(
        token=token,
        action=parsed_action,
        account_id=account_id,
        expires_at=expires_at,
    )


def authed_post(
    settings: Settings,
    handler: Callable[[web.Request, int], Awaitable[web.Response]],
    *,
    failure_message: str = MSG_UNAVAILABLE,
) -> Callable[[web.Request], Awaitable[web.Response]]:
    """Wrap an authenticated Mini App POST handler with identity and error mapping."""

    async def wrapped(request: web.Request) -> web.Response:
        user_id = resolve_identity(request, settings)
        if user_id is None:
            return _unauthorized()
        try:
            return await handler(request, user_id)
        except Exception as exc:  # noqa: BLE001 - typed application errors carry public_code
            return _failure(exc, failure_message)

    return wrapped


@dataclass(frozen=True, slots=True)
class RateLimitConfig:
    """Tiered HTTP rate-limit bounds protecting Aster API weight and operator logs."""

    enabled: bool = True
    unauth_per_min: float = 30.0
    unauth_burst: int = 15
    read_per_min: float = 120.0
    read_burst: int = 40
    mutation_per_min: float = 24.0
    mutation_burst: int = 12
    client_log_per_min: float = 10.0
    client_log_burst: int = 5
    refresh_cooldown_s: float = 5.0
    max_buckets: int = 4096
    clock: Callable[[], float] = time.monotonic


@dataclass(slots=True)
class _TokenBucket:
    tokens: float
    updated_at: float


class MiniAppRateLimiter:
    """Bounded in-RAM token-bucket + refresh-cooldown limiter for Mini App API routes."""

    def __init__(self, config: RateLimitConfig | None = None) -> None:
        self.config = config or RateLimitConfig()
        self._buckets: OrderedDict[tuple[str, str], _TokenBucket] = OrderedDict()
        self._refresh_stamps: OrderedDict[tuple[int, str], float] = OrderedDict()

    def _consume(self, tier: str, key: str, *, per_min: float, burst: int) -> int | None:
        if not self.config.enabled:
            return None
        now = self.config.clock()
        rate_per_s = per_min / 60.0
        bucket_key = (tier, key)
        bucket = self._buckets.get(bucket_key)
        if bucket is None:
            bucket = _TokenBucket(tokens=float(burst), updated_at=now)
            self._buckets[bucket_key] = bucket
        else:
            elapsed = max(0.0, now - bucket.updated_at)
            bucket.tokens = min(float(burst), bucket.tokens + elapsed * rate_per_s)
            bucket.updated_at = now
            self._buckets.move_to_end(bucket_key)

        while len(self._buckets) > self.config.max_buckets:
            self._buckets.popitem(last=False)

        if bucket.tokens >= 1.0:
            bucket.tokens -= 1.0
            return None
        needed = 1.0 - bucket.tokens
        retry_after = math.ceil(needed / rate_per_s) if rate_per_s > 0 else 60
        return max(1, retry_after)

    def check_request(self, *, path: str, user_id: int | None, ip: str) -> int | None:
        if not self.config.enabled:
            return None
        if user_id is None:
            return self._consume(
                "unauth",
                ip,
                per_min=self.config.unauth_per_min,
                burst=self.config.unauth_burst,
            )
        uid_key = str(user_id)
        if path == "/miniapp/api/client-log":
            return self._consume(
                "client_log",
                uid_key,
                per_min=self.config.client_log_per_min,
                burst=self.config.client_log_burst,
            )
        if path in MUTATION_PATHS:
            return self._consume(
                "mutation",
                uid_key,
                per_min=self.config.mutation_per_min,
                burst=self.config.mutation_burst,
            )
        return self._consume(
            "read",
            uid_key,
            per_min=self.config.read_per_min,
            burst=self.config.read_burst,
        )

    def check_refresh(self, user_id: int, path: str) -> int | None:
        """Enforce 5s cooldown per ``(user_id, endpoint)`` plus mutation tier on refresh=true."""
        if not self.config.enabled:
            return None
        now = self.config.clock()
        key = (user_id, path)
        last = self._refresh_stamps.get(key)
        if last is not None:
            elapsed = now - last
            if elapsed < self.config.refresh_cooldown_s:
                return max(1, math.ceil(self.config.refresh_cooldown_s - elapsed))
        retry = self._consume(
            "mutation",
            str(user_id),
            per_min=self.config.mutation_per_min,
            burst=self.config.mutation_burst,
        )
        if retry is not None:
            return retry
        self._refresh_stamps[key] = now
        self._refresh_stamps.move_to_end(key)
        while len(self._refresh_stamps) > self.config.max_buckets:
            self._refresh_stamps.popitem(last=False)
        return None


def _has_dotfile_segment(request: web.Request) -> bool:
    for candidate in (request.path, unquote(request.raw_path.partition("?")[0])):
        parts = PurePosixPath(candidate).parts
        if any(part.startswith(".") and part not in {".", ".."} for part in parts):
            return True
        raw_segments = candidate.split("/")
        if any(seg.startswith(".") for seg in raw_segments if seg):
            return True
    return False


def _apply_security_headers(
    request: web.Request,
    response: web.StreamResponse,
    settings: Settings,
    *,
    in_prepare_hook: bool = False,
) -> None:
    if response.prepared and not in_prepare_hook:
        return
    headers = response.headers
    headers["X-Content-Type-Options"] = "nosniff"
    headers["Referrer-Policy"] = "no-referrer"
    headers["Permissions-Policy"] = PERMISSIONS_POLICY
    headers["Cross-Origin-Resource-Policy"] = "same-origin"
    if settings.miniapp_public_url.startswith("https://"):
        headers["Strict-Transport-Security"] = "max-age=31536000; includeSubDomains"

    path = request.path
    if path.startswith("/miniapp/api/"):
        headers["Cache-Control"] = "no-store, max-age=0"
        headers["Pragma"] = "no-cache"
    elif path.startswith("/miniapp/assets/") and response.status < 400:
        headers["Cache-Control"] = "public, max-age=31536000, immutable"
    elif path in {"/miniapp", "/miniapp/"} or response.content_type == "text/html":
        headers["Cache-Control"] = "no-store, max-age=0"
        headers["Pragma"] = "no-cache"
        headers["Content-Security-Policy"] = MINIAPP_HTML_CSP
    elif path.startswith("/miniapp"):
        headers["Cache-Control"] = "no-store, max-age=0"
        headers["Pragma"] = "no-cache"


def create_security_headers_middleware(settings: Settings) -> Any:
    @web.middleware
    async def security_headers(request: web.Request, handler: Any) -> web.StreamResponse:
        try:
            response = await handler(request)
        except web.HTTPException as exc:
            _apply_security_headers(request, exc, settings)
            raise
        _apply_security_headers(request, response, settings)
        return response

    return security_headers


def create_security_headers_prepare_hook(settings: Settings) -> Any:
    """Re-apply security headers once FileResponse/HTTPException finalizes status."""

    async def on_response_prepare(request: web.Request, response: web.StreamResponse) -> None:
        _apply_security_headers(request, response, settings, in_prepare_hook=True)

    return on_response_prepare


def create_request_validation_middleware(settings: Settings) -> Any:
    @web.middleware
    async def request_validation(request: web.Request, handler: Any) -> web.StreamResponse:
        if not host_matches_allowlist(request.host, settings):
            return _json_error(400, "invalid_host", MSG_BAD_BODY)
        if _has_dotfile_segment(request):
            return _json_error(404, "not_found", "Ресурс не найден.")
        return await handler(request)

    return request_validation


def create_rate_limit_middleware(settings: Settings, limiter: MiniAppRateLimiter) -> Any:
    @web.middleware
    async def rate_limit(request: web.Request, handler: Any) -> web.StreamResponse:
        path = request.path
        if not path.startswith("/miniapp/api/"):
            return await handler(request)
        if path == "/miniapp/api/live":
            retry = limiter.check_request(
                path=path,
                user_id=None,
                ip=client_ip(request, settings),
            )
        else:
            user_id = resolve_identity(request, settings)
            retry = limiter.check_request(
                path=path,
                user_id=user_id,
                ip=client_ip(request, settings),
            )
        if retry is not None:
            return _json_error(
                429,
                "rate_limited",
                MSG_RATE_LIMITED,
                headers={"Retry-After": str(retry)},
            )
        return await handler(request)

    return rate_limit


__all__ = [
    "ALLOWED_CLIENT_EVENTS",
    "ALLOWED_MINIAPP_CONFIRMATION_ACTIONS",
    "DEV_USER_HEADER",
    "FORBIDDEN_MINIAPP_CONFIRMATION_ACTIONS",
    "INIT_DATA_HEADER",
    "LOOPBACK_HOSTS",
    "LOOPBACK_REMOTES",
    "MAX_BODY_BYTES",
    "MAX_INIT_DATA_BYTES",
    "MINIAPP_HTML_CSP",
    "MSG_ACTION_FAILED",
    "MSG_BAD_BODY",
    "MSG_FORBIDDEN",
    "MSG_INVALID_SESSION",
    "MSG_ONBOARDING_FAILED",
    "MSG_RATE_LIMITED",
    "MSG_UNAVAILABLE",
    "PERMISSIONS_POLICY",
    "PROXY_HEADERS",
    "TESTNET_REST_HOST",
    "MiniAppRateLimiter",
    "RateLimitConfig",
    "_dev_mode_allowed",
    "_error_code",
    "_error_status",
    "_failure",
    "_json_default",
    "_json_dto",
    "_json_dumps",
    "_json_error",
    "_unauthorized",
    "authed_post",
    "client_ip",
    "create_rate_limit_middleware",
    "create_request_validation_middleware",
    "create_security_headers_middleware",
    "create_security_headers_prepare_hook",
    "has_proxy_headers",
    "host_matches_allowlist",
    "is_loopback_host",
    "normalize_origin",
    "parse_confirmation",
    "parse_cursor_int",
    "parse_cursor_str",
    "parse_page_limit",
    "parse_refresh_body",
    "read_strict_json_object",
    "resolve_identity",
]
