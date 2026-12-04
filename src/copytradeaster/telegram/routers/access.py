"""Guest captcha, durable access request, and administrator decision handlers."""

from __future__ import annotations

import logging
from collections.abc import Awaitable, Callable
from datetime import UTC, datetime
from typing import Any

from aiogram import Bot, Router
from aiogram.types import CallbackQuery, Message

from copytradeaster.application import models as m
from copytradeaster.config import Settings
from copytradeaster.telegram import access as tg_access
from copytradeaster.telegram import menu as tg_menu
from copytradeaster.telegram.routers.common import (
    _admin_allowed,
    _guest_request_view,
    _open_view,
)

RETRY_COOLDOWN_SECONDS = 60
_WAIT_TEMP = "Временная ошибка. Повторите /start чуть позже."
_WAIT_LIMIT = "Слишком много попыток. Повторите /start через минуту."
logger = logging.getLogger(__name__)


async def _best_effort(action: Callable[[], Awaitable[Any]], label: str) -> bool:
    try:
        await action()
    except Exception as exc:
        logger.warning("%s failed (%s)", label, type(exc).__name__)
        return False
    return True


def create_access_router(
    captcha: tg_access.CaptchaChallengeStore,
    *,
    alert_throttler: tg_access.AdminAlertThrottler | None = None,
) -> Router:
    router = Router(name="telegram_access")
    throttler = alert_throttler or tg_access.AdminAlertThrottler()

    async def _retry_view(app: m.ApplicationProtocol, ctx: m.UserContext) -> tg_menu.MenuView:
        try:
            cur = await app.access_request(ctx.user_id)
            if cur is not None and cur.status is m.AccessRequestStatus.PENDING:
                return tg_menu.render_access_pending(cur)
            if (
                cur is not None
                and cur.decided_at is not None
                and (datetime.now(UTC) - cur.decided_at).total_seconds() < RETRY_COOLDOWN_SECONDS
            ):
                return tg_menu.render_access_wait(
                    "Повторную заявку можно отправить через минуту. Затем снова нажмите /start."
                )
            ch = await captcha.begin(ctx.user_id, ctx.chat_id, force_new=True)
            return tg_menu.render_access_captcha(ch)
        except (m.ApplicationError, tg_access.CaptchaRateLimitedError):
            return tg_menu.render_access_wait("Повторите /start через минуту.")

    async def _answer_view(
        app: m.ApplicationProtocol,
        bot: Bot,
        settings: Settings,
        query: CallbackQuery,
        ctx: m.UserContext,
        data: tg_access.GuestAccessCallback,
    ) -> tg_menu.MenuView:
        try:
            cur = await app.access_request(ctx.user_id)
        except m.ApplicationError:
            cur = None
        if cur is not None and cur.status is m.AccessRequestStatus.PENDING:
            return tg_menu.render_access_pending(cur)
        res = await captcha.verify(ctx.user_id, ctx.chat_id, data.token, data.choice)
        if res is tg_access.CaptchaResult.BLOCKED:
            return tg_menu.render_access_wait(_WAIT_LIMIT)
        if res in {tg_access.CaptchaResult.WRONG, tg_access.CaptchaResult.EXPIRED}:
            notice = (
                "Ответ не подошёл — вот новый пример."
                if res is tg_access.CaptchaResult.WRONG
                else "Проверка устарела — вот новый пример."
            )
            try:
                ch = await captcha.begin(ctx.user_id, ctx.chat_id, force_new=True)
                return tg_menu.render_access_captcha(ch, notice=notice)
            except tg_access.CaptchaRateLimitedError:
                return tg_menu.render_access_wait(_WAIT_LIMIT)
        try:
            u = query.from_user
            req = await app.submit_access_request(
                ctx.user_id, ctx.chat_id, username=u.username, display_name=u.full_name
            )
            if req.created and settings.telegram_admin_ids:
                await _notify_admins_access_request(bot, settings, req, throttler)
            return tg_menu.render_access_pending(req)
        except m.ApplicationError:
            return tg_menu.render_access_wait("Заявка не отправлена. Повторите /start чуть позже.")

    @router.callback_query(tg_access.GuestAccessCallback.filter())
    async def guest_access_callback(
        query: CallbackQuery,
        callback_data: tg_access.GuestAccessCallback,
        menu: tg_menu.MenuEngine,
        bot: Bot,
        user_context: m.UserContext,
        application: m.ApplicationProtocol | None,
        settings: Settings,
    ) -> None:
        if not isinstance(query.message, Message):
            return
        act = callback_data.action
        if user_context.allowed:
            view = await menu.dashboard(user_context.user_id)
        elif application is None:
            view = tg_menu.render_access_wait(_WAIT_TEMP)
        elif act is tg_access.GuestAccessAction.STATUS:
            view = await _guest_request_view(
                user_context, application, captcha, err_text=_WAIT_TEMP, limit_text=_WAIT_TEMP
            )
        elif act is tg_access.GuestAccessAction.RETRY:
            view = await _retry_view(application, user_context)
        else:
            view = await _answer_view(
                application, bot, settings, query, user_context, callback_data
            )
        await _open_view(menu, bot, user_context, view, query)

    @router.callback_query(tg_access.AccessDecisionCallback.filter())
    async def access_decision_callback(
        query: CallbackQuery,
        callback_data: tg_access.AccessDecisionCallback,
        menu: tg_menu.MenuEngine,
        bot: Bot,
        user_context: m.UserContext,
        application: m.ApplicationProtocol | None,
        settings: Settings,
    ) -> None:
        if application is None or not _admin_allowed(user_context, settings):
            return
        try:
            decision = await application.admin_decide_access(
                user_context.user_id,
                callback_data.request_id,
                approve=callback_data.action is tg_access.AccessDecisionAction.APPROVE,
            )
        except m.ApplicationError:
            return
        menu_sent = await _notify_applicant(menu, bot, decision)
        if not isinstance(msg := query.message, Message):
            return
        uid, cid, mid = user_context.user_id, msg.chat.id, msg.message_id
        async with menu.sessions.serialized(uid, cid, mid):
            s = await menu.sessions.get(uid, cid, mid)
            if s is not None and s.screen is tg_menu.Screen.ADMIN_REQUESTS:
                view = await menu.admin_access_requests(uid, revision=s.revision + 1)
                await _open_view(menu, bot, user_context, view, query)
                return
            text = tg_menu.access_decision_text(decision, menu_sent=menu_sent)
            await _best_effort(
                lambda: msg.edit_text(text, reply_markup=None, parse_mode=None),
                "access decision card retirement",
            )

    return router


async def _notify_applicant(
    menu: tg_menu.MenuEngine, bot: Bot, d: m.AccessRequestDTO
) -> bool | None:
    if not d.decision_changed:
        return None
    if d.status is m.AccessRequestStatus.APPROVED:
        try:
            view = await menu.dashboard(d.user_id)
            await menu.open(bot, user_id=d.user_id, chat_id=d.chat_id, view=view)
            return True
        except Exception as exc:
            logger.warning("approved user menu delivery failed (%s)", type(exc).__name__)
            return False
    if d.status is m.AccessRequestStatus.REJECTED:
        text = "Доступ пока не подтверждён. Если это ошибка, через минуту снова откройте /start."
        await _best_effort(
            lambda: bot.send_message(chat_id=d.chat_id, text=text, parse_mode=None),
            "rejected user notification delivery",
        )
    return None


async def _notify_admins_access_request(
    bot: Bot,
    settings: Settings,
    request: m.AccessRequestDTO,
    throttler: tg_access.AdminAlertThrottler,
) -> None:
    if (mode := throttler.decide()) == "suppress":
        return
    if mode == "digest":
        text = (
            "Поступило несколько новых заявок на доступ.\n"
            "Откройте раздел «Заявки» в админке, чтобы рассмотреть их."
        )
        markup, label = None, "access request digest delivery"
    else:
        text, markup = tg_menu.access_request_card(request)
        label = "access request admin delivery"
    for aid in settings.telegram_admin_ids:
        await _best_effort(
            lambda a=aid: bot.send_message(
                chat_id=a, text=text, reply_markup=markup, parse_mode=None
            ),
            label,
        )
