"""Read-only Mini App POST handlers."""

from __future__ import annotations

from collections.abc import Callable
from typing import Any

from aiohttp import web

from copytradeaster.application.models import ActivityFilter, ApplicationProtocol
from copytradeaster.config import Settings
from copytradeaster.miniapp import transport as _tr
from copytradeaster.miniapp.security import MiniAppRateLimiter

_ACTIVITY_FILTERS = frozenset(v.value for v in ActivityFilter)
_TRADE_SPECS = (
    ("cursor", "str", "Некорректный курсор истории.", None, True),
    ("limit", "int", "Некорректный размер страницы.", None, True),
    ("symbol", "str", "Некорректный инструмент.", None, True),
)
_TRADE_EVENT_SPECS = (
    ("trade_ref", "str", "Некорректная ссылка на сделку.", None, False),
    ("fills_cursor", "str", "Некорректный курсор исполнений.", None, True),
    ("events_cursor", "cursor_int", "Некорректный курсор истории.", None, True),
    ("cursor", "cursor_int", "Некорректный курсор истории.", 0, False),
    ("limit", "int", "Некорректный размер страницы.", None, True),
    ("fills_limit", "int", "Некорректный размер страницы.", None, True),
    ("events_limit", "int", "Некорректный размер страницы.", None, True),
)
_FEED_SPECS = (
    ("cursor", "feed_cursor", "Некорректный курсор истории.", 0, True),
    ("limit", "int", "Некорректный размер страницы.", None, True),
)


def _activity_filter(body: dict[str, Any]) -> str | None:
    filt = body.get("filter", "all")
    return filt if isinstance(filt, str) and filt in _ACTIVITY_FILTERS else None


def build_read_handlers(
    settings: Settings, application: ApplicationProtocol, limiter: MiniAppRateLimiter
) -> dict[str, Callable[[web.Request], Any]]:
    """Build all read-only Mini App POST handlers with strict JSON validation."""

    async def activity(body: dict[str, Any], uid: int) -> web.Response:
        page = body.get("page", 0)
        if isinstance(page, bool) or not isinstance(page, int) or page < 0:
            return _tr.bad_input("Некорректный номер страницы журнала.")
        if (filt := _activity_filter(body)) is None:
            return _tr.bad_input("Некорректный фильтр журнала.")
        return _tr._json_dto(await application.activity(uid, page=page, filter=filt))

    async def trades(body: dict[str, Any], uid: int) -> web.Response:
        period = body.get("period", "7d")
        if not isinstance(period, str) or period not in {"7d", "30d", "all"}:
            return _tr.bad_input("Некорректный период истории.")
        parsed, err = _tr.parse_fields(body, _TRADE_SPECS)
        return err or _tr._json_dto(await application.trades(uid, period=period, **parsed))

    async def trade(body: dict[str, Any], uid: int) -> web.Response:
        parsed, err = _tr.parse_fields(body, (_TRADE_EVENT_SPECS[0],))
        return err or _tr._json_dto(await application.trade(uid, parsed["trade_ref"]))

    async def trade_events(body: dict[str, Any], uid: int) -> web.Response:
        parsed, err = _tr.parse_fields(body, _TRADE_EVENT_SPECS)
        return err or _tr._json_dto(
            await application.trade_events(uid, parsed.pop("trade_ref"), **parsed)
        )

    async def activity_feed(body: dict[str, Any], uid: int) -> web.Response:
        if (filt := _activity_filter(body)) is None:
            return _tr.bad_input("Некорректный фильтр журнала.")
        parsed, err = _tr.parse_fields(body, _FEED_SPECS)
        return err or _tr._json_dto(await application.activity_feed(uid, filter=filt, **parsed))

    def jp(fn: Any, *keys: str, empty: bool = False) -> Any:
        return _tr.json_post(settings, frozenset(keys), fn, allow_empty=empty)

    return {
        "session": _tr.empty_post(settings, application, "miniapp_session"),
        "dashboard": _tr.refresh_post(settings, limiter, application, "dashboard"),
        "positions": _tr.refresh_post(settings, limiter, application, "positions"),
        "activity": jp(activity, "page", "filter", empty=True),
        "trades": jp(trades, "period", "cursor", "limit", "symbol", empty=True),
        "trade": jp(trade, "trade_ref"),
        "trade_events": jp(trade_events, *(k for k, *_ in _TRADE_EVENT_SPECS)),
        "activity_feed": jp(activity_feed, "filter", "cursor", "limit", empty=True),
        "notifications": _tr.empty_post(settings, application, "notification_settings"),
        "risk": _tr.empty_post(settings, application, "risk"),
        "risk_preview": _tr.empty_post(settings, application, "risk_preview"),
        "status": _tr.refresh_post(settings, limiter, application, "status"),
        "account_builder": _tr.refresh_post(settings, limiter, application, "account_builder"),
    }
