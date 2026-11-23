"""Administrator Telegram router: dashboard, requests, allow-list, followers, reconcile."""

from __future__ import annotations

import contextlib

from aiogram import Bot, F, Router
from aiogram.exceptions import AiogramError
from aiogram.filters import StateFilter
from aiogram.fsm.context import FSMContext
from aiogram.types import CallbackQuery, Message

from copytradeaster.application.models import ApplicationError, ApplicationProtocol, UserContext
from copytradeaster.config import Settings
from copytradeaster.telegram.flow import AdminUserFlow
from copytradeaster.telegram.menu import (
    MenuAction,
    MenuCallback,
    MenuEngine,
    follower_selection_key,
    render_admin_user_confirmation,
    render_error,
    render_prompt,
)
from copytradeaster.telegram.routers.common import (
    _admin_allowed,
    _callback_scope,
    _open_callback_view,
)


def create_admin_router() -> Router:
    router = Router(name="telegram_admin")

    @router.callback_query(MenuCallback.filter(F.action == MenuAction.ADMIN))
    async def admin(
        query: CallbackQuery,
        callback_data: MenuCallback,
        state: FSMContext,
        menu: MenuEngine,
        bot: Bot,
        user_context: UserContext,
        settings: Settings,
    ) -> None:
        async with _callback_scope(
            query, callback_data, menu, user_context, state=state, clear_fsm=True
        ) as accepted:
            if not accepted:
                return
            if not _admin_allowed(user_context, settings):
                view = render_error("Недоступно.", callback_data.revision + 1)
            else:
                view = await menu.admin(user_context.user_id, callback_data.revision + 1)
            await _open_callback_view(menu, bot, query, user_context, view)

    @router.callback_query(MenuCallback.filter(F.action == MenuAction.ADMIN_REQUESTS))
    async def admin_access_requests(
        query: CallbackQuery,
        callback_data: MenuCallback,
        state: FSMContext,
        menu: MenuEngine,
        bot: Bot,
        user_context: UserContext,
        settings: Settings,
    ) -> None:
        async with _callback_scope(
            query, callback_data, menu, user_context, state=state, clear_fsm=True
        ) as accepted:
            if not accepted:
                return
            if not _admin_allowed(user_context, settings):
                view = render_error("Недоступно.", callback_data.revision + 1)
            else:
                try:
                    view = await menu.admin_access_requests(
                        user_context.user_id,
                        page=max(0, callback_data.page),
                        revision=callback_data.revision + 1,
                    )
                except ApplicationError:
                    view = render_error(
                        "Список заявок временно недоступен.",
                        callback_data.revision + 1,
                    )
            await _open_callback_view(menu, bot, query, user_context, view)

    @router.callback_query(MenuCallback.filter(F.action == MenuAction.ADMIN_USERS))
    async def admin_users(
        query: CallbackQuery,
        callback_data: MenuCallback,
        state: FSMContext,
        menu: MenuEngine,
        bot: Bot,
        user_context: UserContext,
        settings: Settings,
    ) -> None:
        async with _callback_scope(
            query, callback_data, menu, user_context, state=state, clear_fsm=True
        ) as accepted:
            if not accepted:
                return
            if not _admin_allowed(user_context, settings):
                view = render_error("Недоступно.", callback_data.revision + 1)
            else:
                try:
                    view = await menu.admin_users(
                        user_context.user_id,
                        page=max(0, callback_data.page),
                        revision=callback_data.revision + 1,
                    )
                except ApplicationError:
                    view = render_error(
                        "Список пользователей временно недоступен.",
                        callback_data.revision + 1,
                    )
            await _open_callback_view(menu, bot, query, user_context, view)

    @router.callback_query(MenuCallback.filter(F.action == MenuAction.ADMIN_USER_ADD))
    async def admin_user_add(
        query: CallbackQuery,
        callback_data: MenuCallback,
        menu: MenuEngine,
        bot: Bot,
        state: FSMContext,
        user_context: UserContext,
        settings: Settings,
    ) -> None:
        async with _callback_scope(query, callback_data, menu, user_context) as accepted:
            if not accepted:
                return
            if not _admin_allowed(user_context, settings):
                await state.clear()
                view = render_error("Недоступно.", callback_data.revision + 1)
            else:
                await state.set_state(AdminUserFlow.telegram_user_id)
                view = render_prompt(
                    "Резервная выдача доступа\n\n"
                    "Пришлите числовой Telegram ID пользователя. Обычная регистрация "
                    "проходит автоматически через заявку.\n"
                    "Отмена: /cancel",
                    callback_data.revision + 1,
                )
            await _open_callback_view(menu, bot, query, user_context, view)

    @router.message(StateFilter(AdminUserFlow.telegram_user_id))
    async def admin_user_id(
        message: Message,
        state: FSMContext,
        menu: MenuEngine,
        bot: Bot,
        user_context: UserContext,
        settings: Settings,
    ) -> None:
        if not _admin_allowed(user_context, settings):
            await state.clear()
            return
        raw = (message.text or "").strip()
        try:
            target_user_id = int(raw)
            if target_user_id <= 0 or raw != str(target_user_id):
                raise ValueError
        except ValueError:
            with contextlib.suppress(AiogramError):
                await message.answer("Нужен только положительный числовой Telegram ID.")
            return
        await state.clear()
        await menu.open(
            bot,
            user_id=user_context.user_id,
            chat_id=user_context.chat_id,
            view=render_admin_user_confirmation(target_user_id),
        )

    @router.callback_query(MenuCallback.filter(F.action == MenuAction.ADMIN_USER_ALLOW))
    async def admin_user_allow(
        query: CallbackQuery,
        callback_data: MenuCallback,
        state: FSMContext,
        menu: MenuEngine,
        bot: Bot,
        user_context: UserContext,
        application: ApplicationProtocol | None,
        settings: Settings,
    ) -> None:
        async with _callback_scope(
            query, callback_data, menu, user_context, state=state, clear_fsm=True
        ) as accepted:
            if not accepted:
                return
            try:
                if not _admin_allowed(user_context, settings) or application is None:
                    raise ApplicationError("admin access denied")
                target_user_id = int(callback_data.key)
                await application.admin_allow_user(user_context.user_id, target_user_id)
                view = await menu.admin_users(
                    user_context.user_id,
                    revision=callback_data.revision + 1,
                )
            except (ApplicationError, ValueError):
                view = render_error("Не удалось разрешить доступ.", callback_data.revision + 1)
            await _open_callback_view(menu, bot, query, user_context, view)

    @router.callback_query(MenuCallback.filter(F.action == MenuAction.ADMIN_USER_TOGGLE))
    async def admin_user_toggle(
        query: CallbackQuery,
        callback_data: MenuCallback,
        state: FSMContext,
        menu: MenuEngine,
        bot: Bot,
        user_context: UserContext,
        application: ApplicationProtocol | None,
        settings: Settings,
    ) -> None:
        async with _callback_scope(
            query, callback_data, menu, user_context, state=state, clear_fsm=True
        ) as accepted:
            if not accepted:
                return
            try:
                if not _admin_allowed(user_context, settings) or application is None:
                    raise ApplicationError("admin access denied")
                target_user_id = int(callback_data.key)
                users = await application.admin_users(
                    user_context.user_id,
                    page=max(0, callback_data.page),
                )
                selected = next(
                    (item for item in users.items if item.user_id == target_user_id),
                    None,
                )
                if selected is None or selected.is_admin:
                    raise ValueError("stale user selection")
                await application.admin_set_user_access(
                    user_context.user_id,
                    target_user_id,
                    not selected.access_enabled,
                )
                view = await menu.admin_users(
                    user_context.user_id,
                    page=users.page,
                    revision=callback_data.revision + 1,
                )
            except (ApplicationError, ValueError):
                view = render_error("Не удалось изменить доступ.", callback_data.revision + 1)
            await _open_callback_view(menu, bot, query, user_context, view)

    @router.callback_query(MenuCallback.filter(F.action == MenuAction.ADMIN_FOLLOWERS))
    async def admin_followers(
        query: CallbackQuery,
        callback_data: MenuCallback,
        state: FSMContext,
        menu: MenuEngine,
        bot: Bot,
        user_context: UserContext,
        settings: Settings,
    ) -> None:
        async with _callback_scope(
            query, callback_data, menu, user_context, state=state, clear_fsm=True
        ) as accepted:
            if not accepted:
                return
            if not _admin_allowed(user_context, settings):
                view = render_error("Недоступно.", callback_data.revision + 1)
            else:
                try:
                    view = await menu.admin_followers(
                        user_context.user_id,
                        page=max(0, callback_data.page),
                        revision=callback_data.revision + 1,
                    )
                except ApplicationError:
                    view = render_error(
                        "Список счетов временно недоступен.",
                        callback_data.revision + 1,
                    )
            await _open_callback_view(menu, bot, query, user_context, view)

    @router.callback_query(MenuCallback.filter(F.action == MenuAction.ADMIN_FOLLOWER_RECONCILE))
    async def admin_follower_reconcile(
        query: CallbackQuery,
        callback_data: MenuCallback,
        state: FSMContext,
        menu: MenuEngine,
        bot: Bot,
        user_context: UserContext,
        application: ApplicationProtocol | None,
        settings: Settings,
    ) -> None:
        async with _callback_scope(
            query, callback_data, menu, user_context, state=state, clear_fsm=True
        ) as accepted:
            if not accepted:
                return
            try:
                if not _admin_allowed(user_context, settings) or application is None:
                    raise ApplicationError("admin access denied")
                followers = await application.admin_followers(
                    user_context.user_id,
                    page=max(0, callback_data.page),
                )
                selected = next(
                    (
                        item
                        for item in followers.items
                        if follower_selection_key(item.account_id) == callback_data.key
                    ),
                    None,
                )
                if selected is None:
                    raise ValueError("stale follower selection")
                await application.admin_reconcile(
                    user_context.user_id,
                    selected.account_id,
                )
                view = await menu.admin_followers(
                    user_context.user_id,
                    page=followers.page,
                    revision=callback_data.revision + 1,
                )
            except (ApplicationError, ValueError):
                view = render_error("Пересверка не выполнена.", callback_data.revision + 1)
            await _open_callback_view(menu, bot, query, user_context, view)

    @router.callback_query(MenuCallback.filter(F.action == MenuAction.ADMIN_RECONCILE))
    async def admin_reconcile(
        query: CallbackQuery,
        callback_data: MenuCallback,
        state: FSMContext,
        menu: MenuEngine,
        bot: Bot,
        user_context: UserContext,
        application: ApplicationProtocol | None,
        settings: Settings,
    ) -> None:
        async with _callback_scope(
            query, callback_data, menu, user_context, state=state, clear_fsm=True
        ) as accepted:
            if not accepted:
                return
            if not _admin_allowed(user_context, settings):
                view = render_error("Недоступно.", callback_data.revision + 1)
            elif application is None:
                view = render_error("Админ-сервис временно недоступен.", callback_data.revision + 1)
            else:
                try:
                    await application.admin_reconcile(user_context.user_id)
                    view = await menu.admin(user_context.user_id, callback_data.revision + 1)
                except ApplicationError:
                    view = render_error("Пересверка не выполнена.", callback_data.revision + 1)
            await _open_callback_view(menu, bot, query, user_context, view)

    return router


__all__ = ["create_admin_router"]
