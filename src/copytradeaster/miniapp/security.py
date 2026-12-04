"""Mini App HTTP security boundary: Host/Origin allowlists, rate limits, and headers."""

from __future__ import annotations

import math
import re
import time
from collections import OrderedDict
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any
from urllib.parse import unquote, urlsplit

from aiohttp import web

from copytradeaster.config import Settings

LOOPBACK_REMOTES = frozenset({"127.0.0.1", "::1"})
LOOPBACK_HOSTS = frozenset({"127.0.0.1", "localhost", "::1", "[::1]"})
PROXY_HEADERS = ("X-Forwarded-For", "CF-Connecting-IP", "Forwarded", "X-Real-IP", "CF-Ray")
MUTATION_PATHS = frozenset(
    f"/miniapp/api/{p}"
    for p in (
        "live-ticket",
        "notifications/enabled",
        "risk/percent",
        "pause",
        "resume",
        "confirmation/begin",
        "confirmation/confirm",
        "builder/prepare",
        "builder/submit",
        "builder/resume-attempt",
        "builder/recover",
        "builder/reauthorize-prepare",
        "builder/reauthorize-submit",
    )
)
PERMISSIONS_POLICY = "camera=(), microphone=(), geolocation=(), payment=(), usb=()"
MINIAPP_HTML_CSP = (
    "default-src 'self'; script-src 'self' https://telegram.org; "
    "style-src 'self' 'unsafe-inline'; img-src 'self' data: https:; "
    "connect-src 'self' wss: https://*.walletconnect.com https://*.walletconnect.org "
    "wss://*.walletconnect.com wss://*.walletconnect.org "
    "https://*.web3modal.org https://*.reown.com; "
    "frame-src https://verify.walletconnect.com https://verify.walletconnect.org "
    "https://secure.walletconnect.com https://secure.walletconnect.org; "
    "frame-ancestors https://web.telegram.org https://webk.telegram.org "
    "https://webz.telegram.org https://*.telegram.org; "
    "base-uri 'none'; form-action 'none'; object-src 'none'"
)
_HOST_RE = re.compile(r"^(?:\[([0-9a-f:.]+)\]|([^\s/\\@:\[][^\s/\\@:]*))(?::([1-9][0-9]{0,4}))?$")


def has_proxy_headers(request: web.Request) -> bool:
    return any(h in request.headers for h in PROXY_HEADERS)


def _bracket(host: str) -> str:
    return f"[{host}]" if ":" in host and not host.startswith("[") else host


def _parse_host_header(host_header: str) -> tuple[str, int | None] | None:
    if not (m := _HOST_RE.fullmatch((host_header or "").strip().lower())):
        return None
    host = f"[{m.group(1)}]" if m.group(1) is not None else m.group(2)
    if (port_s := m.group(3)) is None:
        return host, None
    return (host, port) if 1 <= (port := int(port_s)) <= 65535 else None


def is_loopback_host(host_header: str) -> bool:
    return (p := _parse_host_header(host_header)) is not None and p[0] in LOOPBACK_HOSTS


def normalize_origin(origin: str) -> str | None:
    p = urlsplit((origin or "").strip())
    scheme = p.scheme.lower()
    if (
        scheme not in {"http", "https"}
        or not p.hostname
        or p.path not in {"", "/"}
        or p.query
        or p.fragment
    ):
        return None
    try:
        port = p.port
    except ValueError:
        return None
    host, default = _bracket(p.hostname.lower()), 443 if scheme == "https" else 80
    return f"{scheme}://{host}" if port in {None, default} else f"{scheme}://{host}:{port}"


def host_matches_allowlist(host_header: str, settings: Settings) -> bool:
    """Allow loopback hosts, configured bind host, or configured public host."""
    if (parsed := _parse_host_header(host_header)) is None:
        return False
    hostname, port = parsed
    if hostname in LOOPBACK_HOSTS:
        return True
    bind = (settings.miniapp_bind_host or "").strip().lower()
    if bind and bind not in {"0.0.0.0", "::"} and hostname == _bracket(bind):
        return True
    if settings.miniapp_public_url:
        p = urlsplit(settings.miniapp_public_url)
        if (pub := (p.hostname or "").lower()) and hostname == _bracket(pub):
            return port in {None, 80, 443} if p.port is None else port == p.port
    return False


def client_ip(request: web.Request, settings: Settings) -> str:
    """Resolve client IP trusting Cloudflare/XFF only from loopback behind public URL."""
    remote = request.remote or "unknown"
    if remote in LOOPBACK_REMOTES and settings.miniapp_public_url:
        cf = request.headers.get("CF-Connecting-IP", "").strip()
        xff = request.headers.get("X-Forwarded-For", "").split(",", 1)[0].strip()
        if found := cf or xff:
            return found[:64]
    return remote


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


class MiniAppRateLimiter:
    """Bounded in-RAM token-bucket + refresh-cooldown limiter for Mini App API routes."""

    def __init__(self, config: RateLimitConfig | None = None) -> None:
        self.config = config or RateLimitConfig()
        self._buckets: OrderedDict[tuple[str, str], list[float]] = OrderedDict()
        self._refresh_stamps: OrderedDict[tuple[int, str], float] = OrderedDict()

    def _put(self, store: OrderedDict[Any, Any], key: Any, value: Any) -> None:
        store[key] = value
        store.move_to_end(key)
        while len(store) > self.config.max_buckets:
            store.popitem(last=False)

    def _consume(self, tier: str, key: str) -> int | None:
        cfg = self.config
        if not cfg.enabled:
            return None
        rate_s = float(getattr(cfg, f"{tier}_per_min")) / 60.0
        burst = float(getattr(cfg, f"{tier}_burst"))
        now, bkey = cfg.clock(), (tier, key)
        b = self._buckets.get(bkey)
        b = [burst, now] if b is None else [min(burst, b[0] + max(0.0, now - b[1]) * rate_s), now]
        self._put(self._buckets, bkey, b)
        if b[0] >= 1.0:
            b[0] -= 1.0
            return None
        return max(1, math.ceil((1.0 - b[0]) / rate_s) if rate_s > 0 else 60)

    def check_request(self, *, path: str, user_id: int | None, ip: str) -> int | None:
        if user_id is None:
            return self._consume("unauth", ip)
        tier = (
            "client_log"
            if path == "/miniapp/api/client-log"
            else ("mutation" if path in MUTATION_PATHS else "read")
        )
        return self._consume(tier, str(user_id))

    def check_refresh(self, user_id: int, path: str) -> int | None:
        cfg = self.config
        if not cfg.enabled:
            return None
        now, key = cfg.clock(), (user_id, path)
        if (last := self._refresh_stamps.get(key)) is not None and (
            el := now - last
        ) < cfg.refresh_cooldown_s:
            return max(1, math.ceil(cfg.refresh_cooldown_s - el))
        if (retry := self._consume("mutation", str(user_id))) is not None:
            return retry
        self._put(self._refresh_stamps, key, now)
        return None


def security_hooks(settings: Settings) -> tuple[list[Any], Any]:
    """Build security middleware (host/dotfile validation + headers) and response prepare hook."""

    def apply(req: web.Request, resp: web.StreamResponse, *, in_prepare: bool = False) -> None:
        if resp.prepared and not in_prepare:
            return
        h, path = resp.headers, req.path
        h["X-Content-Type-Options"], h["Referrer-Policy"] = "nosniff", "no-referrer"
        h["Permissions-Policy"], h["Cross-Origin-Resource-Policy"] = (
            PERMISSIONS_POLICY,
            "same-origin",
        )
        if settings.miniapp_public_url.startswith("https://"):
            h["Strict-Transport-Security"] = "max-age=31536000; includeSubDomains"
        if path.startswith("/miniapp/assets/") and resp.status < 400:
            h["Cache-Control"] = "public, max-age=31536000, immutable"
        elif path.startswith("/miniapp") or resp.content_type == "text/html":
            h["Cache-Control"], h["Pragma"] = "no-store, max-age=0", "no-cache"
            if not path.startswith("/miniapp/api/") and (
                path in {"/miniapp", "/miniapp/"} or resp.content_type == "text/html"
            ):
                h["Content-Security-Policy"] = MINIAPP_HTML_CSP

    @web.middleware
    async def security_middleware(request: web.Request, handler: Any) -> web.StreamResponse:
        raw_path = unquote(request.raw_path.partition("?")[0])
        if not host_matches_allowlist(request.host, settings):
            resp: web.StreamResponse = web.json_response(
                {"error": "invalid_host", "message": "Некорректный формат запроса."}, status=400
            )
        elif any(s.startswith(".") for p in (request.path, raw_path) for s in p.split("/") if s):
            resp = web.json_response(
                {"error": "not_found", "message": "Ресурс не найден."}, status=404
            )
        else:
            try:
                resp = await handler(request)
            except web.HTTPException as exc:
                apply(request, exc)
                raise
        apply(request, resp)
        return resp

    async def on_prepare(request: web.Request, response: web.StreamResponse) -> None:
        apply(request, response, in_prepare=True)

    return [security_middleware], on_prepare
