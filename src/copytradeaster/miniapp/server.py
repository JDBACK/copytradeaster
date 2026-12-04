"""Mini App aiohttp composition root and bounded AppRunner lifecycle."""

from __future__ import annotations

import contextlib
from pathlib import Path
from typing import TYPE_CHECKING

from aiohttp import web

from copytradeaster.application.models import ApplicationProtocol
from copytradeaster.config import Settings
from copytradeaster.logging_utils import get_logger
from copytradeaster.miniapp import transport as _tr
from copytradeaster.miniapp.handlers_read import build_read_handlers
from copytradeaster.miniapp.handlers_write import build_write_handlers
from copytradeaster.miniapp.security import MiniAppRateLimiter, RateLimitConfig, security_hooks
from copytradeaster.miniapp.ws import build_ws_handlers

if TYPE_CHECKING:
    from copytradeaster.miniapp.live import MiniAppLiveRuntime

log = get_logger(__name__)
INIT_DATA_HEADER = _tr.INIT_DATA_HEADER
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
    r = build_read_handlers(settings, application, limiter)
    w, ws = build_write_handlers(settings, application), build_ws_handlers(settings, live)
    sec_mws, prepare_hook = security_hooks(settings)
    mws = [*sec_mws, _tr.create_rate_limit_middleware(settings, limiter)]
    app = web.Application(client_max_size=_tr.MAX_BODY_BYTES, middlewares=mws)
    app.on_response_prepare.append(prepare_hook)
    reauth_p, reauth_s = w["builder_reauthorize_prepare"], w["builder_reauthorize_submit"]
    app.router.add_post("/miniapp/api/session", r["session"])
    app.router.add_post("/miniapp/api/live-ticket", ws["live_ticket"])
    app.router.add_get("/miniapp/api/live", ws["live_socket"])
    app.router.add_post("/miniapp/api/client-log", w["client_log"])
    app.router.add_post("/miniapp/api/dashboard", r["dashboard"])
    app.router.add_post("/miniapp/api/positions", r["positions"])
    app.router.add_post("/miniapp/api/activity", r["activity"])
    app.router.add_post("/miniapp/api/activity/feed", r["activity_feed"])
    app.router.add_post("/miniapp/api/trades", r["trades"])
    app.router.add_post("/miniapp/api/trade", r["trade"])
    app.router.add_post("/miniapp/api/trade/events", r["trade_events"])
    app.router.add_post("/miniapp/api/notifications", r["notifications"])
    app.router.add_post("/miniapp/api/notifications/enabled", w["notifications_set"])
    app.router.add_post("/miniapp/api/risk", r["risk"])
    app.router.add_post("/miniapp/api/risk/preview", r["risk_preview"])
    app.router.add_post("/miniapp/api/risk/percent", w["risk_set"])
    app.router.add_post("/miniapp/api/status", r["status"])
    app.router.add_post("/miniapp/api/pause", w["pause"])
    app.router.add_post("/miniapp/api/resume", w["resume"])
    app.router.add_post("/miniapp/api/confirmation/begin", w["confirmation_begin"])
    app.router.add_post("/miniapp/api/confirmation/confirm", w["confirmation_confirm"])
    app.router.add_post("/miniapp/api/builder/prepare", w["builder_prepare"])
    app.router.add_post("/miniapp/api/builder/submit", w["builder_submit"])
    app.router.add_post("/miniapp/api/builder/resume-attempt", w["builder_resume_attempt"])
    app.router.add_post("/miniapp/api/builder/recover", w["builder_recover"])
    app.router.add_post("/miniapp/api/account-builder", r["account_builder"])
    app.router.add_post("/miniapp/api/builder/reauthorize-prepare", reauth_p)
    app.router.add_post("/miniapp/api/builder/reauthorize-submit", reauth_s)

    if (
        settings.miniapp_static_dir is not None
        and (static := Path(settings.miniapp_static_dir)).is_dir()
    ):

        async def index(_req: web.Request) -> web.FileResponse:
            return web.FileResponse(static / "index.html")

        async def root_redirect(_req: web.Request) -> web.Response:
            raise web.HTTPFound("/miniapp/")

        # Index handlers must precede add_static on /miniapp/.
        app.router.add_get("/", root_redirect)
        app.router.add_get("/miniapp", index)
        app.router.add_get("/miniapp/", index)
        app.router.add_static("/miniapp/", static)
    else:
        log.warning("miniapp static dir not configured or missing; API-only mode")
    return app


class MiniAppServer:
    """Bounded aiohttp AppRunner lifecycle for the Mini App transport."""

    def __init__(
        self, cfg: Settings, app: ApplicationProtocol, live: MiniAppLiveRuntime | None = None
    ) -> None:
        self._settings, self._application, self._live = cfg, app, live
        self._runner: web.AppRunner | None = None

    @property
    def enabled(self) -> bool:
        return bool(self._settings.miniapp_enabled)

    async def start(self) -> None:
        if not self.enabled:
            return
        app = create_miniapp_app(self._settings, self._application, self._live)
        self._runner = web.AppRunner(
            app, access_log=None, keepalive_timeout=APP_KEEPALIVE_TIMEOUT_S
        )
        await self._runner.setup()
        host, port = self._settings.miniapp_bind_host, self._settings.miniapp_port
        await web.TCPSite(self._runner, host, port).start()
        log.info("miniapp server listening on http://%s:%s/miniapp", host, port)

    async def stop(self) -> None:
        if self._runner is not None:
            with contextlib.suppress(Exception):
                await self._runner.cleanup()
            self._runner = None
