"""Inline one-anchor menu engine over the transport-neutral application protocol."""

from __future__ import annotations

import contextlib
from collections import OrderedDict
from dataclasses import replace
from datetime import UTC, datetime
from decimal import Decimal

from aiogram import Bot
from aiogram.exceptions import TelegramBadRequest
from aiogram.types import CallbackQuery, Message

from copytradeaster.application.models import (
    ActivityFeedPage,
    AdminAccessRequestPage,
    AdminDashboardDTO,
    AdminFollowerPage,
    AdminUserPage,
    ApplicationProtocol,
    DashboardDTO,
    NotificationSettingsDTO,
    RiskDTO,
    StatusDTO,
)
from copytradeaster.telegram.menu.sessions import MenuSession, MenuSessionStore, MenuView
from copytradeaster.telegram.menu.views_admin import (
    render_admin,
    render_admin_access_requests,
    render_admin_followers,
    render_admin_users,
)
from copytradeaster.telegram.menu.views_user import (
    render_activity,
    render_dashboard,
    render_notifications,
    render_risk,
    render_status,
)


def _is_narrow_edit_failure(exc: TelegramBadRequest) -> bool:
    text = str(exc).lower()
    return any(
        marker in text
        for marker in (
            "message is not modified",
            "message to edit not found",
            "message can't be edited",
            "message is inaccessible",
        )
    )


class MenuEngine:
    """Render and update the one-anchor dashboard menu."""

    def __init__(
        self,
        application: ApplicationProtocol | None = None,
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

    async def dashboard(self, user_id: int, revision: int = 0) -> MenuView:
        dto = DashboardDTO()
        if self.application is not None:
            dto = await self.application.dashboard(user_id)
        if self.admin_ids is not None:
            dto = replace(dto, is_admin=dto.is_admin and user_id in self.admin_ids)
        return render_dashboard(
            dto,
            revision,
            direct_onboarding_enabled=self.direct_onboarding_enabled,
        )

    async def status(self, user_id: int, revision: int = 0, refresh: bool = False) -> MenuView:
        dto = StatusDTO()
        if self.application is not None:
            dto = await self.application.status(user_id, refresh=refresh)
        return render_status(dto, revision)

    async def risk(self, user_id: int, revision: int = 0) -> MenuView:
        dto = RiskDTO(risk_percent=Decimal("0.01"))
        if self.application is not None:
            dto = await self.application.risk(user_id)
        return render_risk(dto, revision)

    async def activity(self, user_id: int, page: int = 0, revision: int = 0) -> MenuView:
        # Keep cursor values only, never account DTOs. Every read rechecks ownership.
        cursors = self._activity_cursors.get(user_id)
        if page <= 0 or cursors is None or page >= len(cursors) or page >= 100:
            page, cursors = 0, [None]
        dto = ActivityFeedPage()
        if self.application is not None:
            dto = await self.application.activity_feed(user_id, cursor=cursors[page], limit=5)
        cursors = cursors[: page + 1]
        if dto.next_cursor is not None and page < 99:
            cursors.append(dto.next_cursor)
        self._activity_cursors[user_id] = cursors
        self._activity_cursors.move_to_end(user_id)
        while len(self._activity_cursors) > 128:
            self._activity_cursors.popitem(last=False)
        return render_activity(dto, revision, page=page, miniapp_public_url=self.miniapp_public_url)

    async def notifications(self, user_id: int, revision: int = 0) -> MenuView:
        dto = NotificationSettingsDTO()
        if self.application is not None:
            dto = await self.application.notification_settings(user_id)
        return render_notifications(dto, revision)

    async def admin(self, user_id: int, revision: int = 0) -> MenuView:
        dto = AdminDashboardDTO()
        if self.application is not None:
            dto = await self.application.admin_dashboard(user_id)
        return render_admin(dto, revision)

    async def admin_users(self, user_id: int, page: int = 0, revision: int = 0) -> MenuView:
        dto = AdminUserPage(page=page)
        if self.application is not None:
            dto = await self.application.admin_users(user_id, page=max(0, page))
        return render_admin_users(dto, revision)

    async def admin_followers(self, user_id: int, page: int = 0, revision: int = 0) -> MenuView:
        dto = AdminFollowerPage(page=page)
        if self.application is not None:
            dto = await self.application.admin_followers(user_id, page=max(0, page))
        return render_admin_followers(dto, revision)

    async def admin_access_requests(
        self,
        user_id: int,
        page: int = 0,
        revision: int = 0,
    ) -> MenuView:
        dto = AdminAccessRequestPage(page=page)
        if self.application is not None:
            dto = await self.application.admin_access_requests(user_id, page=max(0, page))
        return render_admin_access_requests(dto, revision)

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
        result: Message | bool | None
        if isinstance(message, Message):
            result = await self._edit_message(message, view)
            if result is False:
                await self.sessions.invalidate(user_id, chat_id, message.message_id)
                result = await bot.send_message(
                    chat_id=chat_id,
                    text=view.text,
                    reply_markup=view.markup,
                    parse_mode=None,
                )
        elif query is not None and query.inline_message_id:
            result = await self._edit_inline(bot, query.inline_message_id, view)
        else:
            result = await bot.send_message(
                chat_id=chat_id,
                text=view.text,
                reply_markup=view.markup,
                parse_mode=None,
            )

        if isinstance(result, Message):
            await self.sessions.remember(
                MenuSession(
                    user_id=user_id,
                    chat_id=chat_id,
                    message_id=result.message_id,
                    screen=view.screen,
                    revision=view.revision,
                    updated_at=datetime.now(UTC),
                )
            )
        elif isinstance(message, Message):
            await self.sessions.remember(
                MenuSession(
                    user_id=user_id,
                    chat_id=chat_id,
                    message_id=message.message_id,
                    screen=view.screen,
                    revision=view.revision,
                    updated_at=datetime.now(UTC),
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
        if query.message is None and not query.inline_message_id:
            return

    async def _edit_message(self, message: Message, view: MenuView) -> Message | bool | None:
        try:
            return await message.edit_text(
                text=view.text,
                reply_markup=view.markup,
                parse_mode=None,
            )
        except TelegramBadRequest as exc:
            if "message is not modified" in str(exc).lower():
                return message
            if _is_narrow_edit_failure(exc):
                return False
            raise

    async def _edit_inline(self, bot: Bot, inline_message_id: str, view: MenuView) -> bool:
        try:
            return await bot.edit_message_text(
                inline_message_id=inline_message_id,
                text=view.text,
                reply_markup=view.markup,
                parse_mode=None,
            )
        except TelegramBadRequest as exc:
            if _is_narrow_edit_failure(exc):
                return False
            raise


__all__ = ["MenuEngine", "_is_narrow_edit_failure"]
