"""Hardened Mini App live-ticket and first-frame-authenticated WebSocket handlers."""

from __future__ import annotations

import asyncio
import contextlib
import json
from collections.abc import Callable
from typing import TYPE_CHECKING, Any

from aiohttp import WSCloseCode, WSMsgType, web

from copytradeaster.config import Settings
from copytradeaster.logging_utils import get_logger
from copytradeaster.miniapp.live_hub import EVICT_SENTINEL, LiveTicketRateLimitError
from copytradeaster.miniapp.transport import (
    LOOPBACK_REMOTES,
    MSG_BAD_BODY,
    MSG_RATE_LIMITED,
    MSG_UNAVAILABLE,
    _json_dumps,
    _json_error,
    _unauthorized,
    has_proxy_headers,
    is_loopback_host,
    normalize_origin,
    read_strict_json_object,
    resolve_identity,
)

if TYPE_CHECKING:
    from copytradeaster.miniapp.live import MiniAppLiveRuntime

log = get_logger(__name__)

WS_MAX_MSG_BYTES = 1024
WS_AUTH_TIMEOUT_S = 5.0
WS_SEND_TIMEOUT_S = 5.0
WS_HEARTBEAT_INTERVAL_S = 10.0


def _allowed_ws_origins(request: web.Request, settings: Settings) -> set[str]:
    allowed: set[str] = set()
    if settings.miniapp_public_url:
        pub = normalize_origin(settings.miniapp_public_url)
        if pub is not None:
            allowed.add(pub)
    if (
        request.remote in LOOPBACK_REMOTES
        and not has_proxy_headers(request)
        and is_loopback_host(request.host)
    ):
        for scheme in ("http", "https"):
            candidate = normalize_origin(f"{scheme}://{request.host}")
            if candidate is not None:
                allowed.add(candidate)
    return allowed


def _origin_is_allowed(request: web.Request, settings: Settings) -> bool:
    origin_header = request.headers.get("Origin")
    if origin_header is not None:
        normalized = normalize_origin(origin_header)
        if normalized is None:
            return False
        return normalized in _allowed_ws_origins(request, settings)

    # Absent Origin is rejected for browser/proxied/non-loopback traffic and
    # allowed solely for direct non-browser loopback probes/tests.
    if request.remote not in LOOPBACK_REMOTES:
        return False
    if has_proxy_headers(request):
        return False
    if any(name.lower().startswith("sec-fetch-") for name in request.headers):
        return False
    return is_loopback_host(request.host)


def _extract_auth_ticket(payload: Any) -> str | None:
    if not isinstance(payload, str):
        return None
    try:
        decoded = json.loads(payload)
    except (TypeError, ValueError):
        return None
    if not isinstance(decoded, dict) or set(decoded.keys()) != {"type", "ticket"}:
        return None
    if decoded.get("type") != "auth":
        return None
    ticket = decoded.get("ticket")
    if not isinstance(ticket, str) or not ticket.strip() or len(ticket) > 256:
        return None
    return ticket.strip()


def build_ws_handlers(
    settings: Settings,
    live: MiniAppLiveRuntime | None,
    *,
    auth_timeout_s: float = WS_AUTH_TIMEOUT_S,
    send_timeout_s: float = WS_SEND_TIMEOUT_S,
    heartbeat_interval_s: float = WS_HEARTBEAT_INTERVAL_S,
) -> dict[str, Callable[[web.Request], Any]]:
    """Build ``live_ticket`` and hardened first-frame-auth ``live_socket`` handlers."""

    async def live_ticket(request: web.Request) -> web.Response:
        user_id = resolve_identity(request, settings)
        if user_id is None:
            return _unauthorized()
        body = await read_strict_json_object(
            request,
            allowed_keys=frozenset(),
            allow_empty_body=True,
        )
        if body is None:
            return _json_error(400, "invalid_input", MSG_BAD_BODY)
        if live is None:
            return _json_error(503, "live_unavailable", MSG_UNAVAILABLE)
        try:
            ticket = await live.issue_ticket(user_id)
        except LiveTicketRateLimitError:
            return _json_error(429, "too_many_tickets", MSG_RATE_LIMITED)
        except Exception as exc:  # noqa: BLE001 - SEC-01: never log raw tracebacks/URLs
            log.warning("live ticket issue failed user_id=%s class=%s", user_id, type(exc).__name__)
            return _json_error(503, "live_unavailable", MSG_UNAVAILABLE)
        if ticket is None:
            return _json_error(403, "live_scope_unavailable", MSG_UNAVAILABLE)
        return web.json_response(ticket)

    async def live_socket(request: web.Request) -> web.StreamResponse:
        if live is None:
            return _json_error(503, "live_unavailable", MSG_UNAVAILABLE)
        if "ticket" in request.query:
            return _json_error(
                400,
                "invalid_auth_transport",
                "Передайте тикет в первом сообщении WebSocket.",
            )
        if not _origin_is_allowed(request, settings):
            return _json_error(403, "invalid_origin", "Недопустимый источник подключения.")
        if not live.hub.try_acquire_pre_auth():
            return _json_error(503, "live_capacity_exceeded", MSG_UNAVAILABLE)

        pre_auth_held = True
        socket = web.WebSocketResponse(
            heartbeat=20.0,
            autoping=True,
            max_msg_size=WS_MAX_MSG_BYTES,
        )
        queue: asyncio.Queue[dict[str, Any]] | None = None
        account_id: str | None = None
        sender: asyncio.Task[None] | None = None
        try:
            await socket.prepare(request)
            try:
                first_frame = await asyncio.wait_for(socket.receive(), timeout=auth_timeout_s)
            except TimeoutError:
                await socket.close(code=4001, message=b"unauthorized")
                return socket

            if first_frame.type != WSMsgType.TEXT:
                await socket.close(code=4001, message=b"unauthorized")
                return socket
            ticket = _extract_auth_ticket(first_frame.data)
            if ticket is None:
                await socket.close(code=4001, message=b"unauthorized")
                return socket
            grant = await live.consume_ticket(ticket)
            if grant is None:
                await socket.close(code=4001, message=b"unauthorized")
                return socket

            live.hub.release_pre_auth()
            pre_auth_held = False

            registered = await live.hub.register_socket(grant.user_id, grant.account_id, socket)
            if registered is None:
                await socket.close(code=WSCloseCode.TRY_AGAIN_LATER, message=b"capacity_exceeded")
                return socket

            queue, initial = registered
            account_id = grant.account_id

            async def _send_json_bounded(payload: dict[str, Any]) -> None:
                await asyncio.wait_for(
                    socket.send_json(payload, dumps=_json_dumps),
                    timeout=send_timeout_s,
                )

            async def send_updates() -> None:
                assert queue is not None
                last_revision = int(initial.get("revision", 0))
                evicted = False
                try:
                    while not socket.closed:
                        try:
                            event = await asyncio.wait_for(
                                queue.get(), timeout=heartbeat_interval_s
                            )
                        except TimeoutError:
                            await _send_json_bounded(
                                {"type": "heartbeat", "revision": last_revision}
                            )
                            continue
                        if event is EVICT_SENTINEL or event.get("type") == "_evict":
                            evicted = True
                            evict_code = event.get("code")
                            if isinstance(evict_code, int) and not socket.closed:
                                raw_reason = event.get("reason", b"")
                                evict_reason = (
                                    raw_reason.encode("utf-8")
                                    if isinstance(raw_reason, str)
                                    else bytes(raw_reason)
                                )
                                with contextlib.suppress(Exception):
                                    await socket.close(code=evict_code, message=evict_reason)
                            return
                        last_revision = int(event.get("revision", last_revision))
                        await _send_json_bounded(event)
                except (ConnectionError, RuntimeError, TimeoutError):
                    pass
                finally:
                    if not evicted and not socket.closed:
                        with contextlib.suppress(Exception):
                            await socket.close()

            # Hello is the revision baseline. Do not let a queued update race
            # ahead of it on a newly upgraded socket.
            await _send_json_bounded(initial)
            sender = asyncio.create_task(send_updates())
            async for message in socket:
                if message.type in {WSMsgType.CLOSE, WSMsgType.CLOSED, WSMsgType.ERROR}:
                    break
                if message.type in {WSMsgType.TEXT, WSMsgType.BINARY}:
                    await socket.close(
                        code=WSCloseCode.POLICY_VIOLATION,
                        message=b"client_frames_forbidden",
                    )
                    break
        except (ConnectionError, RuntimeError, TimeoutError):
            if socket.prepared and not socket.closed:
                with contextlib.suppress(Exception):
                    await socket.close()
        finally:
            if pre_auth_held:
                live.hub.release_pre_auth()
            if sender is not None:
                sender.cancel()
                with contextlib.suppress(asyncio.CancelledError):
                    await sender
            if account_id is not None and queue is not None:
                live.hub.unsubscribe(account_id, queue)
        return socket

    return {
        "live_ticket": live_ticket,
        "live_socket": live_socket,
    }


__all__ = [
    "WS_AUTH_TIMEOUT_S",
    "WS_HEARTBEAT_INTERVAL_S",
    "WS_MAX_MSG_BYTES",
    "WS_SEND_TIMEOUT_S",
    "build_ws_handlers",
]
