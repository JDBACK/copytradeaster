"""Commands and navigation callbacks shared by all Telegram users."""

from __future__ import annotations

import contextlib
from collections.abc import AsyncIterator, Awaitable, Callable
from contextlib import asynccontextmanager
from dataclasses import dataclass

from aiogram import Bot, F, Router
from aiogram.exceptions import AiogramError
from aiogram.filters import Command, CommandObject, StateFilter
from aiogram.fsm.context import FSMContext
from aiogram.types import CallbackQuery, InaccessibleMessage, Message

from copytradeaster.application import models as m
from copytradeaster.config import Settings
from copytradeaster.domain.coercion import maybe_await
from copytradeaster.telegram import menu as tg_menu
from copytradeaster.telegram.access import CaptchaChallengeStore, CaptchaRateLimitedError

_HOW_IT_WORKS_TEXT = (
    "Как это работает\n\n"
    "Копирование повторяет состояние счёта-источника. "
    "Новые входы учитывают выбранный риск, а закрытия и защита "
    "обрабатываются независимо от паузы."
)


@dataclass(slots=True)
class MenuCall:
    query: CallbackQuery
    data: tg_menu.MenuCallback
    state: FSMContext
    menu: tg_menu.MenuEngine
    ctx: m.UserContext
    app: m.ApplicationProtocol | None
    settings: Settings | None
    rev: int
    uid: int
    page: int

    def require_app(self) -> m.ApplicationProtocol:
        if self.app is None:
            raise m.ApplicationError("application protocol is not configured")
        return self.app


def _admin_allowed(context: m.UserContext, settings: Settings | None) -> bool:
    return (
        settings is not None
        and context.role is m.UserRole.ADMIN
        and context.user_id in settings.telegram_admin_ids
    )


def register_menu_action(
    router: Router,
    action: tg_menu.MenuAction | set[tg_menu.MenuAction] | frozenset[tg_menu.MenuAction],
    view_fn: Callable[[MenuCall], tg_menu.MenuView | Awaitable[tg_menu.MenuView]],
    *,
    clear_fsm: bool = True,
    admin_only: bool = False,
    denied_text: str = "Недоступно.",
    error_text: str | None = None,
    catch: tuple[type[Exception], ...] = (m.ApplicationError,),
) -> None:
    cond = F.action == action if isinstance(action, tg_menu.MenuAction) else F.action.in_(action)

    @router.callback_query(tg_menu.MenuCallback.filter(cond))
    async def _handler(
        query: CallbackQuery,
        callback_data: tg_menu.MenuCallback,
        state: FSMContext,
        menu: tg_menu.MenuEngine,
        bot: Bot,
        user_context: m.UserContext,
        application: m.ApplicationProtocol | None = None,
        settings: Settings | None = None,
    ) -> None:
        async with _callback_scope(
            query, callback_data, menu, user_context, state=state, clear_fsm=clear_fsm
        ) as accepted:
            if not accepted:
                return
            rev, cb, ctx = callback_data.revision + 1, callback_data, user_context
            if admin_only and not _admin_allowed(ctx, settings):
                if not clear_fsm:
                    await state.clear()
                view = tg_menu.render_error(denied_text, rev)
            else:
                uid, page = ctx.user_id, max(0, cb.page)
                call = MenuCall(query, cb, state, menu, ctx, application, settings, rev, uid, page)
                try:
                    view = await maybe_await(view_fn(call))
                except catch:
                    if error_text is None:
                        raise
                    view = tg_menu.render_error(error_text, rev)
            await _open_view(menu, bot, ctx, view, query)


async def _guest_request_view(
    ctx: m.UserContext,
    app: m.ApplicationProtocol | None,
    captcha: CaptchaChallengeStore | None,
    *,
    err_text: str = "Временная ошибка. Попробуйте /start чуть позже.",
    limit_text: str = "Слишком много попыток. Повторите /start через минуту.",
) -> tg_menu.MenuView:
    if app is None or captcha is None:
        return tg_menu.render_access_wait(err_text)
    try:
        req = await app.access_request(ctx.user_id)
        if req is not None and req.status is m.AccessRequestStatus.PENDING:
            return tg_menu.render_access_pending(req)
        if req is not None:
            return tg_menu.render_access_rejected()
        return tg_menu.render_access_captcha(await captcha.begin(ctx.user_id, ctx.chat_id))
    except CaptchaRateLimitedError:
        return tg_menu.render_access_wait(limit_text)
    except m.ApplicationError:
        return tg_menu.render_access_wait(err_text)


def create_common_router() -> Router:
    router = Router(name="telegram_common")
    act = tg_menu.MenuAction

    @router.message(Command("start", "menu", "cancel", "help"))
    async def command_handler(
        message: Message,
        command: CommandObject,
        state: FSMContext,
        menu: tg_menu.MenuEngine,
        bot: Bot,
        user_context: m.UserContext,
        application: m.ApplicationProtocol | None = None,
        access_captcha: CaptchaChallengeStore | None = None,
    ) -> None:
        del message
        await state.clear()
        if command.command == "start" and not user_context.allowed:
            view = await _guest_request_view(user_context, application, access_captcha)
        elif command.command == "help":
            view = tg_menu.render_help()
        else:
            view = await menu.dashboard(user_context.user_id)
        await _open_view(menu, bot, user_context, view)

    for action, fn in (
        ({act.HOME, act.BACK}, lambda c: c.menu.dashboard(c.uid, c.rev)),
        (act.HELP, lambda c: tg_menu.render_help(c.rev)),
        (
            act.HOW,
            lambda c: tg_menu.render_prompt(_HOW_IT_WORKS_TEXT, c.rev, screen=tg_menu.Screen.HELP),
        ),
        (act.SECURITY, lambda c: tg_menu.render_help(c.rev, security=True)),
    ):
        register_menu_action(router, action, fn)

    @router.message(StateFilter(None))
    async def neutral_message(message: Message) -> None:
        if message.chat.type == "private":
            with contextlib.suppress(AiogramError):
                await message.answer("Используйте /menu или кнопки меню.")

    return router


@asynccontextmanager
async def _callback_scope(
    query: CallbackQuery,
    cb: tg_menu.MenuCallback,
    menu: tg_menu.MenuEngine,
    ctx: m.UserContext,
    *,
    state: FSMContext | None = None,
    clear_fsm: bool = False,
) -> AsyncIterator[bool]:
    msg = query.message
    if isinstance(msg, InaccessibleMessage):
        yield False
        return
    if not isinstance(msg, Message):
        allowed = bool(query.inline_message_id)
        if allowed and clear_fsm and state:
            await state.clear()
        yield allowed
        return
    uid, cid, mid = ctx.user_id, msg.chat.id, msg.message_id
    async with menu.sessions.serialized(uid, cid, mid):
        accepted = await menu.sessions.accept_revision(uid, cid, mid, cb.revision)
        if clear_fsm and state:
            await state.clear()
        if not accepted:
            await menu.stale(query, already_answered=True)
            cur = await menu.sessions.get(uid, cid, mid)
            rev = cur.revision + 1 if cur else cb.revision + 1
            await _open_view(menu, query.bot, ctx, await menu.dashboard(uid, rev), query)
        yield accepted


async def _open_view(
    menu: tg_menu.MenuEngine,
    bot: Bot,
    ctx: m.UserContext,
    view: tg_menu.MenuView,
    query: CallbackQuery | None = None,
) -> None:
    msg = query.message if query is not None and isinstance(query.message, Message) else None
    await menu.open(
        bot, user_id=ctx.user_id, chat_id=ctx.chat_id, view=view, message=msg, query=query
    )
