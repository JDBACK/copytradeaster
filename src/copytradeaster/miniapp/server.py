"""Mini App aiohttp composition root and bounded AppRunner lifecycle."""

from __future__ import annotations

import contextlib
from pathlib import Path
from typing import TYPE_CHECKING

from aiohttp import web

from copytradeaster.application.models import ApplicationProtocol
from copytradeaster.config import Settings
from copytradeaster.logging_utils import get_logger
from copytradeaster.miniapp.handlers_read import build_read_handlers
from copytradeaster.miniapp.handlers_write import build_write_handlers
from copytradeaster.miniapp.transport import (
    ALLOWED_CLIENT_EVENTS,
    DEV_USER_HEADER,
    INIT_DATA_HEADER,
    MAX_BODY_BYTES,
    TESTNET_REST_HOST,
    MiniAppRateLimiter,
    RateLimitConfig,
    _dev_mode_allowed,
    _error_code,
    _error_status,
    _json_default,
    _json_dto,
    _json_dumps,
    _json_error,
    create_rate_limit_middleware,
    create_request_validation_middleware,
    create_security_headers_middleware,
    create_security_headers_prepare_hook,
)
from copytradeaster.miniapp.ws import build_ws_handlers

if TYPE_CHECKING:
    from copytradeaster.miniapp.live import MiniAppLiveRuntime

log = get_logger(__name__)
APP_KEEPALIVE_TIMEOUT_S = 15.0


def create_miniapp_app(
    settings: Settings,
    application: ApplicationProtocol,
    live: MiniAppLiveRuntime | None = None,
    *,
    rate_limits: RateLimitConfig | None = None,
) -> web.Application:
    """Build the Mini App aiohttp application (27 POST API routes + live WS + static)."""
    limiter = MiniAppRateLimiter(rate_limits)
    reads = build_read_handlers(settings, application, limiter)
    writes = build_write_handlers(settings, application)
    ws = build_ws_handlers(settings, live)

    app = web.Application(
        client_max_size=MAX_BODY_BYTES,
        middlewares=[
            create_security_headers_middleware(settings),
            create_request_validation_middleware(settings),
            create_rate_limit_middleware(settings, limiter),
        ],
    )
    app.on_response_prepare.append(create_security_headers_prepare_hook(settings))
    app.router.add_post("/miniapp/api/session", reads["session"])
    app.router.add_post("/miniapp/api/live-ticket", ws["live_ticket"])
    app.router.add_get("/miniapp/api/live", ws["live_socket"])
    app.router.add_post("/miniapp/api/client-log", writes["client_log"])
    app.router.add_post("/miniapp/api/dashboard", reads["dashboard"])
    app.router.add_post("/miniapp/api/positions", reads["positions"])
    app.router.add_post("/miniapp/api/activity", reads["activity"])
    app.router.add_post("/miniapp/api/activity/feed", reads["activity_feed"])
    app.router.add_post("/miniapp/api/trades", reads["trades"])
    app.router.add_post("/miniapp/api/trade", reads["trade"])
    app.router.add_post("/miniapp/api/trade/events", reads["trade_events"])
    app.router.add_post("/miniapp/api/notifications", reads["notifications"])
    app.router.add_post("/miniapp/api/notifications/enabled", writes["notifications_set"])
    app.router.add_post("/miniapp/api/risk", reads["risk"])
    app.router.add_post("/miniapp/api/risk/preview", reads["risk_preview"])
    app.router.add_post("/miniapp/api/risk/percent", writes["risk_set"])
    app.router.add_post("/miniapp/api/status", reads["status"])
    app.router.add_post("/miniapp/api/pause", writes["pause"])
    app.router.add_post("/miniapp/api/resume", writes["resume"])
    app.router.add_post("/miniapp/api/confirmation/begin", writes["confirmation_begin"])
    app.router.add_post("/miniapp/api/confirmation/confirm", writes["confirmation_confirm"])
    app.router.add_post("/miniapp/api/builder/prepare", writes["builder_prepare"])
    app.router.add_post("/miniapp/api/builder/submit", writes["builder_submit"])
    app.router.add_post("/miniapp/api/builder/resume-attempt", writes["builder_resume_attempt"])
    app.router.add_post("/miniapp/api/builder/recover", writes["builder_recover"])
    reauth_prepare = writes["builder_reauthorize_prepare"]
    reauth_submit = writes["builder_reauthorize_submit"]
    app.router.add_post("/miniapp/api/account-builder", reads["account_builder"])
    app.router.add_post("/miniapp/api/builder/reauthorize-prepare", reauth_prepare)
    app.router.add_post("/miniapp/api/builder/reauthorize-submit", reauth_submit)

    static_dir: Path | None = settings.miniapp_static_dir
    if static_dir is not None and Path(static_dir).is_dir():
        static_path = Path(static_dir)

        async def index(_request: web.Request) -> web.FileResponse:
            return web.FileResponse(static_path / "index.html")

        async def root_redirect(_request: web.Request) -> web.Response:
            raise web.HTTPFound("/miniapp/")

        # Route order matters: index handlers must precede the static mount.
        app.router.add_get("/", root_redirect)
        app.router.add_get("/miniapp", index)
        app.router.add_get("/miniapp/", index)
        app.router.add_static("/miniapp/", static_path)
    else:
        log.warning("miniapp static dir not configured or missing; API-only mode")

    return app


class MiniAppServer:
    """Bounded aiohttp AppRunner lifecycle for the Mini App transport."""

    def __init__(
        self,
        settings: Settings,
        application: ApplicationProtocol,
        live: MiniAppLiveRuntime | None = None,
    ) -> None:
        self._settings = settings
        self._application = application
        self._live = live
        self._runner: web.AppRunner | None = None

    @property
    def enabled(self) -> bool:
        return bool(self._settings.miniapp_enabled)

    async def start(self) -> None:
        if not self.enabled:
            return
        app = create_miniapp_app(self._settings, self._application, self._live)
        self._runner = web.AppRunner(
            app,
            access_log=None,
            keepalive_timeout=APP_KEEPALIVE_TIMEOUT_S,
        )
        await self._runner.setup()
        site = web.TCPSite(
            self._runner,
            self._settings.miniapp_bind_host,
            self._settings.miniapp_port,
        )
        await site.start()
        log.info(
            "miniapp server listening on http://%s:%s/miniapp",
            self._settings.miniapp_bind_host,
            self._settings.miniapp_port,
        )

    async def stop(self) -> None:
        if self._runner is None:
            return
        with contextlib.suppress(Exception):
            await self._runner.cleanup()
        self._runner = None


__all__ = [
    "ALLOWED_CLIENT_EVENTS",
    "APP_KEEPALIVE_TIMEOUT_S",
    "DEV_USER_HEADER",
    "INIT_DATA_HEADER",
    "MAX_BODY_BYTES",
    "TESTNET_REST_HOST",
    "MiniAppServer",
    "RateLimitConfig",
    "_dev_mode_allowed",
    "_error_code",
    "_error_status",
    "_json_default",
    "_json_dto",
    "_json_dumps",
    "_json_error",
    "create_miniapp_app",
]
