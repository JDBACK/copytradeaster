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
from copytradeaster.miniapp import security as _sec
from copytradeaster.miniapp import transport as _tr
from copytradeaster.miniapp.live_hub import LiveTicketRateLimitError

if TYPE_CHECKING:
    from copytradeaster.miniapp.live import MiniAppLiveRuntime

log = get_logger(__name__)
WS_MAX_MSG_BYTES = 1024
WS_AUTH_TIMEOUT_S, WS_SEND_TIMEOUT_S, WS_HEARTBEAT_INTERVAL_S = 5.0, 5.0, 10.0


def _origin_is_allowed(request: web.Request, cfg: Settings) -> bool:
    loopback = (
        request.remote in _sec.LOOPBACK_REMOTES
        and not _sec.has_proxy_headers(request)
        and _sec.is_loopback_host(request.host)
    )
    if (origin := request.headers.get("Origin")) is None:
        # Absent Origin is accepted only for direct non-browser loopback probes/tests.
        return loopback and not any(n.lower().startswith("sec-fetch-") for n in request.headers)
    if (norm := _sec.normalize_origin(origin)) is None:
        return False
    pub = _sec.normalize_origin(cfg.miniapp_public_url) if cfg.miniapp_public_url else None
    allowed = {pub} if pub else set()
    if loopback:
        allowed |= {
            c for s in ("http", "https") if (c := _sec.normalize_origin(f"{s}://{request.host}"))
        }
    return norm in allowed


def _extract_ticket(payload: Any) -> str | None:
    if not isinstance(payload, str):
        return None
    try:
        d = json.loads(payload)
    except (TypeError, ValueError):
        return None
    if not isinstance(d, dict) or set(d) != {"type", "ticket"} or d.get("type") != "auth":
        return None
    return t.strip() or None if isinstance(t := d.get("ticket"), str) and len(t) <= 256 else None


async def _close_quietly(socket: web.WebSocketResponse, code: int = 1000, msg: bytes = b"") -> None:
    if not socket.closed:
        with contextlib.suppress(Exception):
            await socket.close(code=code, message=msg)


def build_ws_handlers(
    settings: Settings,
    live: MiniAppLiveRuntime | None,
    *,
    auth_timeout_s: float = WS_AUTH_TIMEOUT_S,
    send_timeout_s: float = WS_SEND_TIMEOUT_S,
    heartbeat_interval_s: float = WS_HEARTBEAT_INTERVAL_S,
) -> dict[str, Callable[[web.Request], Any]]:
    """Build ``live_ticket`` and hardened first-frame-auth ``live_socket`` handlers."""
    err = _tr._json_error

    async def live_ticket(request: web.Request) -> web.Response:
        if (uid := _tr.resolve_identity(request, settings)) is None:
            return err(401, "invalid_session", _tr.MSG_INVALID_SESSION)
        if (
            await _tr.read_strict_json_object(
                request, allowed_keys=frozenset(), allow_empty_body=True
            )
            is None
        ):
            return _tr.bad_input()
        if live is None:
            return err(503, "live_unavailable", _tr.MSG_UNAVAILABLE)
        try:
            ticket = await live.issue_ticket(uid)
        except LiveTicketRateLimitError:
            return err(429, "too_many_tickets", _tr.MSG_RATE_LIMITED)
        except Exception as exc:
            log.warning("live ticket issue failed user_id=%s class=%s", uid, type(exc).__name__)
            return err(503, "live_unavailable", _tr.MSG_UNAVAILABLE)
        return (
            err(403, "live_scope_unavailable", _tr.MSG_UNAVAILABLE)
            if ticket is None
            else web.json_response(ticket)
        )

    async def live_socket(request: web.Request) -> web.StreamResponse:
        if live is None:
            return err(503, "live_unavailable", _tr.MSG_UNAVAILABLE)
        if "ticket" in request.query:
            return err(
                400, "invalid_auth_transport", "Передайте тикет в первом сообщении WebSocket."
            )
        if not _origin_is_allowed(request, settings):
            return err(403, "invalid_origin", "Недопустимый источник подключения.")
        if not live.hub.try_acquire_pre_auth():
            return err(503, "live_capacity_exceeded", _tr.MSG_UNAVAILABLE)

        pre_auth, account_id, queue, sender = True, None, None, None
        socket = web.WebSocketResponse(heartbeat=20.0, autoping=True, max_msg_size=WS_MAX_MSG_BYTES)
        try:
            await socket.prepare(request)
            frame = None
            with contextlib.suppress(TimeoutError):
                frame = await asyncio.wait_for(socket.receive(), timeout=auth_timeout_s)
            tok = _extract_ticket(frame.data) if frame and frame.type == WSMsgType.TEXT else None
            if tok is None or (grant := await live.consume_ticket(tok)) is None:
                await socket.close(code=4001, message=b"unauthorized")
                return socket
            live.hub.release_pre_auth()
            pre_auth = False
            if (
                reg := await live.hub.register_socket(grant.user_id, grant.account_id, socket)
            ) is None:
                await socket.close(code=WSCloseCode.TRY_AGAIN_LATER, message=b"capacity_exceeded")
                return socket
            queue, initial, account_id = reg[0], reg[1], grant.account_id

            async def send_json(payload: dict[str, Any]) -> None:
                await asyncio.wait_for(
                    socket.send_json(payload, dumps=_tr._json_dumps), timeout=send_timeout_s
                )

            async def send_updates() -> None:
                assert queue is not None
                last_rev, evicted = int(initial.get("revision", 0)), False
                try:
                    while not socket.closed:
                        try:
                            ev = await asyncio.wait_for(queue.get(), timeout=heartbeat_interval_s)
                        except TimeoutError:
                            await send_json({"type": "heartbeat", "revision": last_rev})
                            continue
                        if ev.get("type") == "_evict":
                            evicted = True
                            if isinstance(code := ev.get("code"), int):
                                raw = ev.get("reason", b"")
                                await _close_quietly(
                                    socket,
                                    code,
                                    raw.encode() if isinstance(raw, str) else bytes(raw),
                                )
                            return
                        last_rev = int(ev.get("revision", last_rev))
                        await send_json(ev)
                except (ConnectionError, RuntimeError, TimeoutError):
                    pass
                finally:
                    if not evicted:
                        await _close_quietly(socket)

            # Hello establishes the revision baseline before any queued update ships.
            await send_json(initial)
            sender = asyncio.create_task(send_updates())
            async for msg in socket:
                if msg.type in {WSMsgType.CLOSE, WSMsgType.CLOSED, WSMsgType.ERROR}:
                    break
                if msg.type in {WSMsgType.TEXT, WSMsgType.BINARY}:
                    await socket.close(
                        code=WSCloseCode.POLICY_VIOLATION, message=b"client_frames_forbidden"
                    )
                    break
        except (ConnectionError, RuntimeError, TimeoutError):
            if socket.prepared:
                await _close_quietly(socket)
        finally:
            if pre_auth:
                live.hub.release_pre_auth()
            if sender is not None:
                sender.cancel()
                with contextlib.suppress(asyncio.CancelledError):
                    await sender
            if account_id is not None and queue is not None:
                live.hub.unsubscribe(account_id, queue)
        return socket

    return {"live_ticket": live_ticket, "live_socket": live_socket}
