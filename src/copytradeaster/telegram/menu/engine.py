"""Inline one-anchor menu engine over the transport-neutral application protocol."""

from __future__ import annotations

import contextlib
from collections import OrderedDict
from collections.abc import Callable
from dataclasses import replace
from datetime import UTC, datetime
from decimal import Decimal
from typing import Any

from aiogram import Bot
from aiogram.exceptions import TelegramBadRequest
from aiogram.types import CallbackQuery, Message

from copytradeaster.application import models as m
from copytradeaster.telegram.menu import views_admin as va
from copytradeaster.telegram.menu import views_user as vu
from copytradeaster.telegram.menu.sessions import MenuSession, MenuSessionStore, MenuView

_NARROW_EDIT_MARKERS = (
    "message is not modified",
    "message to edit not found",
    "message can't be edited",
    "message is inaccessible",
)
_VIEWS: dict[str, tuple[str, Callable[..., Any], Callable[[Any, int], MenuView]]] = {
    "status": ("status", m.StatusDTO, vu.render_status),
    "risk": ("risk", lambda: m.RiskDTO(risk_percent=Decimal("0.01")), vu.render_risk),
    "notifications": ("notification_settings", m.NotificationSettingsDTO, vu.render_notifications),
    "admin": ("admin_dashboard", m.AdminDashboardDTO, va.render_admin),
    "admin_users": ("admin_users", m.AdminUserPage, va.render_admin_users),
    "admin_followers": ("admin_followers", m.AdminFollowerPage, va.render_admin_followers),
    "admin_access_requests": (
        "admin_access_requests",
        m.AdminAccessRequestPage,
        va.render_admin_access_requests,
    ),
}


def _is_narrow_edit_failure(exc: TelegramBadRequest) -> bool:
    text = str(exc).lower()
    return any(marker in text for marker in _NARROW_EDIT_MARKERS)


class MenuEngine:
    """Render and update the one-anchor dashboard menu."""

    def __init__(
        self,
        application: m.ApplicationProtocol | None = None,
        sessions: MenuSessionStore | None = None,
        admin_ids: set[int] | frozenset[int] | None = None,
        miniapp_public_url: str | None = None,
        *,
        direct_onboarding_enabled: bool = True,
    ) -> None:
        self.application = application
        self.sessions = sessions or MenuSessionStore()
        self.miniapp_public_url = miniapp_public_url
        self.admin_ids = admin_ids
        self.direct_onboarding_enabled = bool(direct_onboarding_enabled)
        self._activity_cursors: OrderedDict[int, list[str | None]] = OrderedDict()

    async def _view(
        self, key: str, rev: int, uid: int, *, page: int | None = None, **kw: Any
    ) -> MenuView:
        attr, factory, renderer = _VIEWS[key]
        if self.application is None:
            dto = factory(page=page) if page is not None else factory()
        else:
            call_kw = {"page": max(0, page), **kw} if page is not None else kw
            dto = await getattr(self.application, attr)(uid, **call_kw)
        return renderer(dto, rev)

    async def dashboard(self, user_id: int, revision: int = 0) -> MenuView:
        dto = await self.application.dashboard(user_id) if self.application else m.DashboardDTO()
        if self.admin_ids is not None:
            dto = replace(dto, is_admin=dto.is_admin and user_id in self.admin_ids)
        return vu.render_dashboard(
            dto, revision, direct_onboarding_enabled=self.direct_onboarding_enabled
        )

    async def status(self, user_id: int, revision: int = 0, refresh: bool = False) -> MenuView:
        return await self._view("status", revision, user_id, refresh=refresh)

    async def risk(self, user_id: int, revision: int = 0) -> MenuView:
        return await self._view("risk", revision, user_id)

    async def notifications(self, user_id: int, revision: int = 0) -> MenuView:
        return await self._view("notifications", revision, user_id)

    async def admin(self, user_id: int, revision: int = 0) -> MenuView:
        return await self._view("admin", revision, user_id)

    async def admin_users(self, user_id: int, page: int = 0, revision: int = 0) -> MenuView:
        return await self._view("admin_users", revision, user_id, page=page)

    async def admin_followers(self, user_id: int, page: int = 0, revision: int = 0) -> MenuView:
        return await self._view("admin_followers", revision, user_id, page=page)

    async def admin_access_requests(
        self, user_id: int, page: int = 0, revision: int = 0
    ) -> MenuView:
        return await self._view("admin_access_requests", revision, user_id, page=page)

    async def activity(self, user_id: int, page: int = 0, revision: int = 0) -> MenuView:
        cursors = self._activity_cursors.get(user_id)
        if page <= 0 or cursors is None or page >= len(cursors) or page >= 100:
            page, cursors = 0, [None]
        dto = (
            await self.application.activity_feed(user_id, cursor=cursors[page], limit=5)
            if self.application is not None
            else m.ActivityFeedPage()
        )
        cursors = cursors[: page + 1]
        if dto.next_cursor is not None and page < 99:
            cursors.append(dto.next_cursor)
        self._activity_cursors[user_id] = cursors
        self._activity_cursors.move_to_end(user_id)
        while len(self._activity_cursors) > 128:
            self._activity_cursors.popitem(last=False)
        return vu.render_activity(
            dto, revision, page=page, miniapp_public_url=self.miniapp_public_url
        )

    async def open(
        self,
        bot: Bot,
        *,
        user_id: int,
        chat_id: int,
        view: MenuView,
        message: Message | None = None,
        query: CallbackQuery | None = None,
    ) -> Message | bool | None:
        """Send a new anchor or edit a regular/inline anchor."""
        kw = {"text": view.text, "reply_markup": view.markup, "parse_mode": None}
        result: Message | bool | None = None
        if isinstance(message, Message):
            result = await self._edit(message.edit_text(**kw), on_unchanged=message)
            if result is False:
                await self.sessions.invalidate(user_id, chat_id, message.message_id)
                result = None
        elif query is not None and query.inline_message_id:
            result = await self._edit(
                bot.edit_message_text(inline_message_id=query.inline_message_id, **kw)
            )
        if result is None:
            result = await bot.send_message(chat_id=chat_id, **kw)
        if isinstance(target := result if isinstance(result, Message) else message, Message):
            await self.sessions.remember(
                MenuSession(
                    user_id,
                    chat_id,
                    target.message_id,
                    view.screen,
                    view.revision,
                    datetime.now(UTC),
                )
            )
        return result

    async def stale(self, query: CallbackQuery, *, already_answered: bool = False) -> None:
        """Answer an old callback and remove its buttons when possible."""
        if not already_answered:
            await query.answer("Меню устарело", show_alert=False, cache_time=0)
        if isinstance(query.message, Message):
            with contextlib.suppress(TelegramBadRequest):
                await query.message.edit_reply_markup(reply_markup=None)

    async def _edit(
        self, coro: Any, *, on_unchanged: Message | None = None
    ) -> Message | bool | None:
        try:
            return await coro
        except TelegramBadRequest as exc:
            if on_unchanged is not None and "message is not modified" in str(exc).lower():
                return on_unchanged
            if _is_narrow_edit_failure(exc):
                return False
            raise
