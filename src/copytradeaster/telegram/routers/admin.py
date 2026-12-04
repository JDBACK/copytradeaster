"""Administrator Telegram router: dashboard, requests, allow-list, followers, reconcile."""

from __future__ import annotations

import contextlib

from aiogram import Bot, Router
from aiogram.exceptions import AiogramError
from aiogram.filters import StateFilter
from aiogram.fsm.context import FSMContext
from aiogram.types import Message

from copytradeaster.application.models import ApplicationError, UserContext
from copytradeaster.config import Settings
from copytradeaster.telegram import menu as tg_menu
from copytradeaster.telegram.flow import AdminUserFlow
from copytradeaster.telegram.routers.common import (
    MenuCall,
    _admin_allowed,
    _open_view,
    register_menu_action,
)


def create_admin_router() -> Router:
    router = Router(name="telegram_admin")
    act = tg_menu.MenuAction

    async def _user_add(c: MenuCall) -> tg_menu.MenuView:
        await c.state.set_state(AdminUserFlow.telegram_user_id)
        return tg_menu.render_prompt(
            "Резервная выдача доступа\n\n"
            "Пришлите числовой Telegram ID пользователя. Обычная регистрация "
            "проходит автоматически через заявку.\nОтмена: /cancel",
            c.rev,
        )

    async def _user_allow(c: MenuCall) -> tg_menu.MenuView:
        await c.require_app().admin_allow_user(c.uid, int(c.data.key))
        return await c.menu.admin_users(c.uid, revision=c.rev)

    async def _user_toggle(c: MenuCall) -> tg_menu.MenuView:
        app, target_id = c.require_app(), int(c.data.key)
        users = await app.admin_users(c.uid, page=c.page)
        selected = next((u for u in users.items if u.user_id == target_id), None)
        if selected is None or selected.is_admin:
            raise ValueError("stale user selection")
        await app.admin_set_user_access(c.uid, target_id, not selected.access_enabled)
        return await c.menu.admin_users(c.uid, page=users.page, revision=c.rev)

    async def _follower_reconcile(c: MenuCall) -> tg_menu.MenuView:
        app = c.require_app()
        followers = await app.admin_followers(c.uid, page=c.page)
        selected = next(
            (
                f
                for f in followers.items
                if tg_menu.follower_selection_key(f.account_id) == c.data.key
            ),
            None,
        )
        if selected is None:
            raise ValueError("stale follower selection")
        await app.admin_reconcile(c.uid, selected.account_id)
        return await c.menu.admin_followers(c.uid, page=followers.page, revision=c.rev)

    async def _reconcile(c: MenuCall) -> tg_menu.MenuView:
        if c.app is None:
            return tg_menu.render_error("Админ-сервис временно недоступен.", c.rev)
        await c.app.admin_reconcile(c.uid)
        return await c.menu.admin(c.uid, c.rev)

    for action, fn, err in (
        (act.ADMIN, lambda c: c.menu.admin(c.uid, c.rev), None),
        (
            act.ADMIN_REQUESTS,
            lambda c: c.menu.admin_access_requests(c.uid, page=c.page, revision=c.rev),
            "Список заявок временно недоступен.",
        ),
        (
            act.ADMIN_USERS,
            lambda c: c.menu.admin_users(c.uid, page=c.page, revision=c.rev),
            "Список пользователей временно недоступен.",
        ),
        (
            act.ADMIN_FOLLOWERS,
            lambda c: c.menu.admin_followers(c.uid, page=c.page, revision=c.rev),
            "Список счетов временно недоступен.",
        ),
        (act.ADMIN_RECONCILE, _reconcile, "Пересверка не выполнена."),
    ):
        register_menu_action(router, action, fn, admin_only=True, error_text=err)

    register_menu_action(router, act.ADMIN_USER_ADD, _user_add, clear_fsm=False, admin_only=True)
    for action, fn, err in (
        (act.ADMIN_USER_ALLOW, _user_allow, "Не удалось разрешить доступ."),
        (act.ADMIN_USER_TOGGLE, _user_toggle, "Не удалось изменить доступ."),
        (act.ADMIN_FOLLOWER_RECONCILE, _follower_reconcile, "Пересверка не выполнена."),
    ):
        register_menu_action(
            router,
            action,
            fn,
            admin_only=True,
            denied_text=err,
            error_text=err,
            catch=(ApplicationError, ValueError),
        )

    @router.message(StateFilter(AdminUserFlow.telegram_user_id))
    async def admin_user_id(
        message: Message,
        state: FSMContext,
        menu: tg_menu.MenuEngine,
        bot: Bot,
        user_context: UserContext,
        settings: Settings,
    ) -> None:
        if not _admin_allowed(user_context, settings):
            await state.clear()
            return
        raw = (message.text or "").strip()
        try:
            target_id = int(raw)
            if target_id <= 0 or raw != str(target_id):
                raise ValueError
        except ValueError:
            with contextlib.suppress(AiogramError):
                await message.answer("Нужен только положительный числовой Telegram ID.")
            return
        await state.clear()
        await _open_view(menu, bot, user_context, tg_menu.render_admin_user_confirmation(target_id))

    return router
