"""Authenticated aiohttp HTTP receiver for the v1 Signal Bridge."""

from __future__ import annotations

import contextlib
import hmac
import json
from collections.abc import Awaitable, Callable
from typing import Any

from aiohttp import web
from pydantic import ValidationError

from copytradeaster.bridge.protocol import BridgeHeartbeatPayload, BridgeMasterStatePayload
from copytradeaster.bridge.source import SignalBridgeSource
from copytradeaster.logging_utils import error_category, get_logger

log = get_logger(__name__)

MASTER_STATE_PATH = "/bridge/v1/master-state"
HEARTBEAT_PATH = "/bridge/v1/heartbeat"
HEALTH_PATH = "/bridge/v1/health"
FOLLOWER_SNAPSHOT_PATH = "/bridge/v1/follower-snapshot"
DEFAULT_MAX_BODY_BYTES = 512 * 1024  # 512 KiB
BRIDGE_KEEPALIVE_TIMEOUT_S = 15.0

FollowerSnapshotProvider = Callable[[str | None, bool], Awaitable[dict[str, Any] | None]]


def _reject_json_constant(token: str) -> Any:
    raise ValueError(f"invalid JSON constant: {token}")


def _extract_bearer_token(request: web.Request) -> str | None:
    raw = request.headers.get("Authorization")
    if not raw:
        return None
    parts = raw.strip().split()
    if len(parts) != 2 or parts[0].lower() != "bearer":
        return None
    token = parts[1]
    return token if token else None


def _is_authorized(request: web.Request, expected_token_bytes: bytes) -> bool:
    provided = _extract_bearer_token(request)
    if provided is None:
        return False
    return hmac.compare_digest(provided.encode("utf-8"), expected_token_bytes)


def _json_response(payload: dict[str, Any], *, status: int = 200) -> web.Response:
    headers = {
        "Cache-Control": "no-store",
        "X-Content-Type-Options": "nosniff",
    }
    if status == 401:
        headers["WWW-Authenticate"] = "Bearer"
    return web.json_response(payload, status=status, headers=headers)


async def _read_json_object(
    request: web.Request, *, max_body_bytes: int
) -> tuple[dict[str, Any] | None, web.Response | None]:
    content_length = request.content_length
    if content_length is not None and content_length > max_body_bytes:
        return None, _json_response({"ok": False, "error": "payload_too_large"}, status=413)
    try:
        raw = await request.read()
    except web.HTTPRequestEntityTooLarge:
        return None, _json_response({"ok": False, "error": "payload_too_large"}, status=413)
    if len(raw) > max_body_bytes:
        return None, _json_response({"ok": False, "error": "payload_too_large"}, status=413)
    try:
        text = raw.decode("utf-8")
        decoded = json.loads(text, parse_constant=_reject_json_constant)
    except (UnicodeDecodeError, json.JSONDecodeError, ValueError):
        return None, _json_response({"ok": False, "error": "invalid_json"}, status=400)
    if not isinstance(decoded, dict):
        return None, _json_response({"ok": False, "error": "expected_json_object"}, status=400)
    return decoded, None


def create_bridge_app(
    source: SignalBridgeSource,
    *,
    token: str,
    max_body_bytes: int = DEFAULT_MAX_BODY_BYTES,
    follower_snapshot_provider: FollowerSnapshotProvider | None = None,
) -> web.Application:
    """Build the authenticated ``aiohttp.web.Application`` for ``/bridge/v1/*``."""
    cleaned_token = token.strip()
    if not cleaned_token:
        raise ValueError("Signal Bridge token must be non-empty")
    if max_body_bytes <= 0:
        raise ValueError("max_body_bytes must be positive")
    expected_token_bytes = cleaned_token.encode("utf-8")

    app = web.Application(client_max_size=max_body_bytes)

    async def handle_master_state(request: web.Request) -> web.Response:
        if not _is_authorized(request, expected_token_bytes):
            log.warning("signal bridge unauthorized request path=%s", MASTER_STATE_PATH)
            return _json_response({"ok": False, "error": "unauthorized"}, status=401)
        data, err = await _read_json_object(request, max_body_bytes=max_body_bytes)
        if err is not None:
            return err
        assert data is not None
        try:
            payload = BridgeMasterStatePayload.model_validate(data)
        except ValidationError as exc:
            log.warning(
                "signal bridge master-state schema rejected (%d error(s))",
                len(exc.errors()),
            )
            return _json_response({"ok": False, "error": "invalid_schema"}, status=400)
        try:
            result = await source.apply_master_state(payload)
        except Exception as exc:  # noqa: BLE001 - never leak internal details over HTTP
            log.error("signal bridge master-state apply failed: %s", error_category(exc))
            return _json_response({"ok": False, "error": "internal_error"}, status=500)
        return _json_response(
            {
                "ok": True,
                "status": result.status,
                "epoch": result.epoch,
                "seq": result.seq,
                "active_positions": result.active_positions,
            }
        )

    async def handle_heartbeat(request: web.Request) -> web.Response:
        if not _is_authorized(request, expected_token_bytes):
            log.warning("signal bridge unauthorized request path=%s", HEARTBEAT_PATH)
            return _json_response({"ok": False, "error": "unauthorized"}, status=401)
        data, err = await _read_json_object(request, max_body_bytes=max_body_bytes)
        if err is not None:
            return err
        assert data is not None
        try:
            payload = BridgeHeartbeatPayload.model_validate(data)
        except ValidationError as exc:
            log.warning(
                "signal bridge heartbeat schema rejected (%d error(s))",
                len(exc.errors()),
            )
            return _json_response({"ok": False, "error": "invalid_schema"}, status=400)
        try:
            result = await source.apply_heartbeat(payload)
        except Exception as exc:  # noqa: BLE001 - never leak internal details over HTTP
            log.error("signal bridge heartbeat apply failed: %s", error_category(exc))
            return _json_response({"ok": False, "error": "internal_error"}, status=500)
        return _json_response(
            {
                "ok": True,
                "bridge_stale": result.bridge_stale,
                "last_seq": result.last_seq,
                "active_positions": result.active_positions,
            }
        )

    async def handle_health(request: web.Request) -> web.Response:
        if not _is_authorized(request, expected_token_bytes):
            log.warning("signal bridge unauthorized request path=%s", HEALTH_PATH)
            return _json_response({"ok": False, "error": "unauthorized"}, status=401)
        status = source.health()
        return _json_response(
            {
                "ok": True,
                "has_initial_state": status.has_initial_state,
                "bridge_stale": status.bridge_stale,
                "epoch": status.epoch,
                "last_seq": status.last_seq,
                "stream_is_live": status.stream_is_live,
                "active_positions": status.active_positions,
            }
        )

    async def handle_follower_snapshot(request: web.Request) -> web.Response:
        if not _is_authorized(request, expected_token_bytes):
            log.warning("signal bridge unauthorized request path=%s", FOLLOWER_SNAPSHOT_PATH)
            return _json_response({"ok": False, "error": "unauthorized"}, status=401)
        if follower_snapshot_provider is None:
            return _json_response({"ok": False, "error": "unavailable"}, status=503)
        account_id = request.query.get("account_id")
        if account_id is not None:
            account_id = account_id.strip() or None
        refresh_raw = (request.query.get("refresh") or "").strip().lower()
        refresh = refresh_raw in {"1", "true", "yes"}
        try:
            snap = await follower_snapshot_provider(account_id, refresh)
        except Exception as exc:  # noqa: BLE001 - never leak internal details over HTTP
            log.error("signal bridge follower-snapshot failed: %s", error_category(exc))
            return _json_response({"ok": False, "error": "internal_error"}, status=500)
        if snap is None:
            return _json_response({"ok": False, "error": "no_snapshot"}, status=503)
        body = {"ok": True, **snap}
        return _json_response(body)

    app.router.add_post(MASTER_STATE_PATH, handle_master_state)
    app.router.add_post(HEARTBEAT_PATH, handle_heartbeat)
    app.router.add_get(HEALTH_PATH, handle_health)
    app.router.add_get(FOLLOWER_SNAPSHOT_PATH, handle_follower_snapshot)
    return app


def _format_base_url(host: str, port: int) -> str:
    if ":" in host and not host.startswith("["):
        return f"http://[{host}]:{port}"
    return f"http://{host}:{port}"


class SignalBridgeServer:
    """Bounded ``aiohttp`` ``AppRunner`` lifecycle for the Signal Bridge receiver.

    Supports binding on loopback (``127.0.0.1``) as well as network interfaces
    (``0.0.0.0``, Tailscale, or VPS IPs) and ephemeral ``port=0`` for tests.
    """

    def __init__(
        self,
        source: SignalBridgeSource,
        *,
        token: str,
        host: str = "127.0.0.1",
        port: int = 8091,
        max_body_bytes: int = DEFAULT_MAX_BODY_BYTES,
        follower_snapshot_provider: FollowerSnapshotProvider | None = None,
    ) -> None:
        cleaned_token = token.strip()
        if not cleaned_token:
            raise ValueError("Signal Bridge token must be non-empty")
        cleaned_host = host.strip()
        if not cleaned_host:
            raise ValueError("Signal Bridge bind host must not be empty")
        if isinstance(port, bool) or not isinstance(port, int) or not 0 <= port <= 65535:
            raise ValueError("Signal Bridge port must be between 0 and 65535")
        if max_body_bytes <= 0:
            raise ValueError("max_body_bytes must be positive")

        self._source = source
        self._token = cleaned_token
        self._host = cleaned_host
        self._configured_port = port
        self._max_body_bytes = max_body_bytes
        self._follower_snapshot_provider = follower_snapshot_provider
        self._runner: web.AppRunner | None = None
        self._site: web.TCPSite | None = None
        self._bound_port: int | None = None

    def __repr__(self) -> str:
        return (
            f"SignalBridgeServer(host={self._host!r}, port={self.port}, running={self.is_running})"
        )

    @property
    def host(self) -> str:
        return self._host

    @property
    def port(self) -> int:
        return self._bound_port if self._bound_port is not None else self._configured_port

    @property
    def base_url(self) -> str:
        return _format_base_url(self._host, self.port)

    @property
    def is_running(self) -> bool:
        return self._runner is not None and self._site is not None

    async def start(self) -> None:
        """Start listening on ``host:port`` (idempotent)."""
        if self.is_running:
            return
        app = create_bridge_app(
            self._source,
            token=self._token,
            max_body_bytes=self._max_body_bytes,
            follower_snapshot_provider=self._follower_snapshot_provider,
        )
        runner = web.AppRunner(
            app,
            access_log=None,
            keepalive_timeout=BRIDGE_KEEPALIVE_TIMEOUT_S,
        )
        await runner.setup()
        try:
            site = web.TCPSite(runner, self._host, self._configured_port)
            await site.start()
        except BaseException:
            with contextlib.suppress(Exception):
                await runner.cleanup()
            raise

        self._runner = runner
        self._site = site
        bound_port = self._configured_port
        server = getattr(site, "_server", None)
        sockets = getattr(server, "sockets", None) if server is not None else None
        if sockets:
            sockname = sockets[0].getsockname()
            if isinstance(sockname, tuple) and len(sockname) >= 2:
                bound_port = int(sockname[1])
        self._bound_port = bound_port
        log.info("signal bridge server listening on %s", self.base_url)

    async def stop(self) -> None:
        """Stop the HTTP server and release sockets (idempotent)."""
        runner = self._runner
        self._runner = None
        self._site = None
        self._bound_port = None
        if runner is None:
            return
        with contextlib.suppress(Exception):
            await runner.cleanup()
        log.info("signal bridge server stopped")


__all__ = [
    "BRIDGE_KEEPALIVE_TIMEOUT_S",
    "DEFAULT_MAX_BODY_BYTES",
    "FOLLOWER_SNAPSHOT_PATH",
    "HEALTH_PATH",
    "HEARTBEAT_PATH",
    "MASTER_STATE_PATH",
    "FollowerSnapshotProvider",
    "SignalBridgeServer",
    "create_bridge_app",
]
