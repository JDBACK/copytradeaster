"""Read-only Mini App POST handlers."""

from __future__ import annotations

from collections.abc import Callable
from typing import Any

from aiohttp import web

from copytradeaster.application.models import ActivityFilter, ApplicationProtocol
from copytradeaster.config import Settings
from copytradeaster.miniapp.transport import (
    MSG_BAD_BODY,
    MSG_RATE_LIMITED,
    MiniAppRateLimiter,
    _json_dto,
    _json_error,
    authed_post,
    parse_cursor_int,
    parse_cursor_str,
    parse_page_limit,
    parse_refresh_body,
    read_strict_json_object,
)

_ACTIVITY_FILTERS = frozenset(value.value for value in ActivityFilter)
_EMPTY_KEYS: frozenset[str] = frozenset()


def build_read_handlers(
    settings: Settings,
    application: ApplicationProtocol,
    limiter: MiniAppRateLimiter,
) -> dict[str, Callable[[web.Request], Any]]:
    """Build all read-only Mini App POST handlers with strict JSON validation."""

    async def _require_empty(request: web.Request) -> web.Response | None:
        body = await read_strict_json_object(
            request,
            allowed_keys=_EMPTY_KEYS,
            allow_empty_body=True,
        )
        if body is None:
            return _json_error(400, "invalid_input", MSG_BAD_BODY)
        return None

    async def _parse_refresh_with_limit(
        request: web.Request,
        user_id: int,
    ) -> tuple[bool | None, web.Response | None]:
        refresh = await parse_refresh_body(request)
        if refresh is None:
            return None, _json_error(400, "invalid_input", MSG_BAD_BODY)
        if refresh:
            retry = limiter.check_refresh(user_id, request.path)
            if retry is not None:
                return None, _json_error(
                    429,
                    "rate_limited",
                    MSG_RATE_LIMITED,
                    headers={"Retry-After": str(retry)},
                )
        return refresh, None

    async def session(request: web.Request, user_id: int) -> web.Response:
        if (err := await _require_empty(request)) is not None:
            return err
        return _json_dto(await application.miniapp_session(user_id))

    async def dashboard(request: web.Request, user_id: int) -> web.Response:
        refresh, err = await _parse_refresh_with_limit(request, user_id)
        if err is not None:
            return err
        return _json_dto(await application.dashboard(user_id, refresh=bool(refresh)))

    async def positions(request: web.Request, user_id: int) -> web.Response:
        refresh, err = await _parse_refresh_with_limit(request, user_id)
        if err is not None:
            return err
        return _json_dto(await application.positions(user_id, refresh=bool(refresh)))

    async def activity(request: web.Request, user_id: int) -> web.Response:
        body = await read_strict_json_object(
            request,
            allowed_keys=frozenset({"page", "filter"}),
            allow_empty_body=True,
        )
        if body is None:
            return _json_error(400, "invalid_input", MSG_BAD_BODY)
        page_raw = body.get("page", 0)
        if isinstance(page_raw, bool) or not isinstance(page_raw, int) or page_raw < 0:
            return _json_error(400, "invalid_input", "Некорректный номер страницы журнала.")
        filter_raw = body.get("filter", "all")
        if not isinstance(filter_raw, str) or filter_raw not in _ACTIVITY_FILTERS:
            return _json_error(400, "invalid_input", "Некорректный фильтр журнала.")
        return _json_dto(await application.activity(user_id, page=page_raw, filter=filter_raw))

    async def trades(request: web.Request, user_id: int) -> web.Response:
        body = await read_strict_json_object(
            request,
            allowed_keys=frozenset({"period", "cursor", "limit", "symbol"}),
            allow_empty_body=True,
        )
        if body is None:
            return _json_error(400, "invalid_input", MSG_BAD_BODY)
        period = body.get("period", "7d")
        if period not in {"7d", "30d", "all"}:
            return _json_error(400, "invalid_input", "Некорректный период истории.")
        cursor = parse_cursor_str(body.get("cursor"))
        if body.get("cursor") is not None and cursor is None:
            return _json_error(400, "invalid_input", "Некорректный курсор истории.")
        limit = parse_page_limit(body.get("limit"))
        if body.get("limit") is not None and limit is None:
            return _json_error(400, "invalid_input", "Некорректный размер страницы.")
        symbol = body.get("symbol")
        if symbol is not None and (not isinstance(symbol, str) or not symbol):
            return _json_error(400, "invalid_input", "Некорректный инструмент.")
        return _json_dto(
            await application.trades(
                user_id, period=period, cursor=cursor, limit=limit, symbol=symbol
            )
        )

    async def trade(request: web.Request, user_id: int) -> web.Response:
        body = await read_strict_json_object(
            request,
            allowed_keys=frozenset({"trade_ref"}),
            allow_empty_body=False,
        )
        if body is None:
            return _json_error(400, "invalid_input", MSG_BAD_BODY)
        trade_ref = body.get("trade_ref")
        if not isinstance(trade_ref, str) or not trade_ref:
            return _json_error(400, "invalid_input", "Некорректная ссылка на сделку.")
        return _json_dto(await application.trade(user_id, trade_ref))

    async def trade_events(request: web.Request, user_id: int) -> web.Response:
        body = await read_strict_json_object(
            request,
            allowed_keys=frozenset(
                {
                    "trade_ref",
                    "cursor",
                    "limit",
                    "fills_cursor",
                    "events_cursor",
                    "fills_limit",
                    "events_limit",
                }
            ),
            allow_empty_body=False,
        )
        if body is None:
            return _json_error(400, "invalid_input", MSG_BAD_BODY)
        trade_ref = body.get("trade_ref")
        if not isinstance(trade_ref, str) or not trade_ref:
            return _json_error(400, "invalid_input", "Некорректная ссылка на сделку.")
        fills_cursor = parse_cursor_str(body.get("fills_cursor"))
        if body.get("fills_cursor") is not None and fills_cursor is None:
            return _json_error(400, "invalid_input", "Некорректный курсор исполнений.")
        events_cursor = parse_cursor_int(body.get("events_cursor"))
        if body.get("events_cursor") is not None and events_cursor is None:
            return _json_error(400, "invalid_input", "Некорректный курсор истории.")
        cursor = parse_cursor_int(body.get("cursor", 0))
        if cursor is None:
            return _json_error(400, "invalid_input", "Некорректный курсор истории.")
        limit = parse_page_limit(body.get("limit"))
        if body.get("limit") is not None and limit is None:
            return _json_error(400, "invalid_input", "Некорректный размер страницы.")
        fills_limit = parse_page_limit(body.get("fills_limit"))
        if body.get("fills_limit") is not None and fills_limit is None:
            return _json_error(400, "invalid_input", "Некорректный размер страницы.")
        events_limit = parse_page_limit(body.get("events_limit"))
        if body.get("events_limit") is not None and events_limit is None:
            return _json_error(400, "invalid_input", "Некорректный размер страницы.")
        return _json_dto(
            await application.trade_events(
                user_id,
                trade_ref,
                cursor=cursor,
                limit=limit,
                fills_cursor=fills_cursor,
                events_cursor=events_cursor,
                fills_limit=fills_limit,
                events_limit=events_limit,
            )
        )

    async def activity_feed(request: web.Request, user_id: int) -> web.Response:
        body = await read_strict_json_object(
            request,
            allowed_keys=frozenset({"filter", "cursor", "limit"}),
            allow_empty_body=True,
        )
        if body is None:
            return _json_error(400, "invalid_input", MSG_BAD_BODY)
        filter_raw = body.get("filter", "all")
        if not isinstance(filter_raw, str) or filter_raw not in _ACTIVITY_FILTERS:
            return _json_error(400, "invalid_input", "Некорректный фильтр журнала.")
        raw_cursor = body.get("cursor", 0)
        cursor: int | str | None
        if isinstance(raw_cursor, str) and raw_cursor.startswith("v1:"):
            cursor = raw_cursor
        else:
            cursor = parse_cursor_int(raw_cursor)
            if raw_cursor is not None and cursor is None:
                return _json_error(400, "invalid_input", "Некорректный курсор истории.")
        limit = parse_page_limit(body.get("limit"))
        if body.get("limit") is not None and limit is None:
            return _json_error(400, "invalid_input", "Некорректный размер страницы.")
        return _json_dto(
            await application.activity_feed(user_id, filter=filter_raw, cursor=cursor, limit=limit)
        )

    async def notifications(request: web.Request, user_id: int) -> web.Response:
        if (err := await _require_empty(request)) is not None:
            return err
        return _json_dto(await application.notification_settings(user_id))

    async def risk(request: web.Request, user_id: int) -> web.Response:
        if (err := await _require_empty(request)) is not None:
            return err
        return _json_dto(await application.risk(user_id))

    async def risk_preview(request: web.Request, user_id: int) -> web.Response:
        if (err := await _require_empty(request)) is not None:
            return err
        return _json_dto(await application.risk_preview(user_id))

    async def status(request: web.Request, user_id: int) -> web.Response:
        refresh, err = await _parse_refresh_with_limit(request, user_id)
        if err is not None:
            return err
        return _json_dto(await application.status(user_id, refresh=bool(refresh)))

    async def account_builder(request: web.Request, user_id: int) -> web.Response:
        refresh, err = await _parse_refresh_with_limit(request, user_id)
        if err is not None:
            return err
        return _json_dto(await application.account_builder(user_id, refresh=bool(refresh)))

    return {
        "session": authed_post(settings, session),
        "dashboard": authed_post(settings, dashboard),
        "positions": authed_post(settings, positions),
        "activity": authed_post(settings, activity),
        "trades": authed_post(settings, trades),
        "trade": authed_post(settings, trade),
        "trade_events": authed_post(settings, trade_events),
        "activity_feed": authed_post(settings, activity_feed),
        "notifications": authed_post(settings, notifications),
        "risk": authed_post(settings, risk),
        "risk_preview": authed_post(settings, risk_preview),
        "status": authed_post(settings, status),
        "account_builder": authed_post(settings, account_builder),
    }


__all__ = ["build_read_handlers"]
