"""Follower dashboard settings, risk, activity, notifications, and confirmation router."""

from __future__ import annotations

import contextlib
from collections.abc import Awaitable, Callable
from decimal import Decimal, InvalidOperation
from typing import Any

from aiogram import Bot, F, Router
from aiogram.exceptions import AiogramError
from aiogram.filters import StateFilter
from aiogram.fsm.context import FSMContext
from aiogram.types import CallbackQuery, Message

from copytradeaster.application.models import (
    ApplicationError,
    ApplicationProtocol,
    Confirmation,
    ConfirmationAction,
    CopyState,
    DashboardDTO,
    RiskUpdateInput,
    UserContext,
)
from copytradeaster.config import Settings
from copytradeaster.telegram.confirmations import SingleUseConfirmationStore
from copytradeaster.telegram.flow import RiskFlow
from copytradeaster.telegram.menu import (
    MenuAction,
    MenuCallback,
    MenuEngine,
    MenuView,
    render_account,
    render_confirmation,
    render_error,
    render_prompt,
)
from copytradeaster.telegram.routers.common import (
    _admin_allowed,
    _callback_scope,
    _open_callback_view,
)

_CONFIRMATION_ACTION_MAP: dict[MenuAction, ConfirmationAction] = {
    MenuAction.RESUME: ConfirmationAction.RESUME,
    MenuAction.DISCONNECT: ConfirmationAction.DISCONNECT,
    MenuAction.ADMIN_PAUSE: ConfirmationAction.GLOBAL_PAUSE,
    MenuAction.ADMIN_RESUME: ConfirmationAction.GLOBAL_RESUME,
    MenuAction.ADMIN_EMERGENCY: ConfirmationAction.GLOBAL_EMERGENCY,
}
_ADMIN_CONFIRM_MENU_ACTIONS = frozenset(
    {
        MenuAction.ADMIN_PAUSE,
        MenuAction.ADMIN_RESUME,
        MenuAction.ADMIN_EMERGENCY,
    }
)
_ADMIN_CONFIRM_HANDLERS: dict[
    ConfirmationAction,
    Callable[[ApplicationProtocol, int, Confirmation], Awaitable[Any]],
] = {
    ConfirmationAction.GLOBAL_PAUSE: lambda app, uid, conf: app.admin_pause(uid, conf),
    ConfirmationAction.GLOBAL_RESUME: lambda app, uid, conf: app.admin_resume(uid, conf),
    ConfirmationAction.GLOBAL_EMERGENCY: lambda app, uid, conf: app.admin_emergency(uid, conf),
}


def create_settings_router(
    confirmations: SingleUseConfirmationStore | None = None,
) -> Router:
    router = Router(name="telegram_settings")
    confirmation_store = confirmations or SingleUseConfirmationStore()

    @router.callback_query(MenuCallback.filter(F.action == MenuAction.STATUS))
    async def status(
        query: CallbackQuery,
        callback_data: MenuCallback,
        state: FSMContext,
        menu: MenuEngine,
        bot: Bot,
        user_context: UserContext,
    ) -> None:
        async with _callback_scope(
            query, callback_data, menu, user_context, state=state, clear_fsm=True
        ) as accepted:
            if accepted:
                await _open_callback_view(
                    menu,
                    bot,
                    query,
                    user_context,
                    await menu.status(user_context.user_id, callback_data.revision + 1),
                )

    @router.callback_query(MenuCallback.filter(F.action == MenuAction.STATUS_REFRESH))
    async def status_refresh(
        query: CallbackQuery,
        callback_data: MenuCallback,
        state: FSMContext,
        menu: MenuEngine,
        bot: Bot,
        user_context: UserContext,
    ) -> None:
        async with _callback_scope(
            query, callback_data, menu, user_context, state=state, clear_fsm=True
        ) as accepted:
            if accepted:
                await _open_callback_view(
                    menu,
                    bot,
                    query,
                    user_context,
                    await menu.status(
                        user_context.user_id,
                        callback_data.revision + 1,
                        refresh=True,
                    ),
                )

    @router.callback_query(MenuCallback.filter(F.action == MenuAction.RISK))
    async def risk(
        query: CallbackQuery,
        callback_data: MenuCallback,
        state: FSMContext,
        menu: MenuEngine,
        bot: Bot,
        user_context: UserContext,
    ) -> None:
        async with _callback_scope(
            query, callback_data, menu, user_context, state=state, clear_fsm=True
        ) as accepted:
            if accepted:
                await _open_callback_view(
                    menu,
                    bot,
                    query,
                    user_context,
                    await menu.risk(user_context.user_id, callback_data.revision + 1),
                )

    @router.callback_query(MenuCallback.filter(F.action == MenuAction.RISK_EDIT))
    async def risk_edit(
        query: CallbackQuery,
        callback_data: MenuCallback,
        menu: MenuEngine,
        bot: Bot,
        state: FSMContext,
        user_context: UserContext,
    ) -> None:
        async with _callback_scope(query, callback_data, menu, user_context) as accepted:
            if not accepted:
                return
            if callback_data.key != "risk":
                await state.clear()
                await _open_callback_view(
                    menu,
                    bot,
                    query,
                    user_context,
                    render_error(
                        "Доступно только изменение риска на стоп.", callback_data.revision + 1
                    ),
                )
                return
            await state.update_data(risk_field=callback_data.key)
            await state.set_state(RiskFlow.value)
            await _open_callback_view(
                menu,
                bot,
                query,
                user_context,
                _risk_prompt(callback_data.key, callback_data.revision + 1),
            )

    @router.callback_query(MenuCallback.filter(F.action == MenuAction.RISK_PRESET))
    async def risk_preset(
        query: CallbackQuery,
        callback_data: MenuCallback,
        state: FSMContext,
        menu: MenuEngine,
        bot: Bot,
        user_context: UserContext,
        application: ApplicationProtocol | None,
    ) -> None:
        async with _callback_scope(
            query, callback_data, menu, user_context, state=state, clear_fsm=True
        ) as accepted:
            if not accepted:
                return
            try:
                if application is None:
                    raise ApplicationError("application protocol is not configured")
                fraction = _parse_risk_preset(callback_data.key, callback_data.page)
                await application.update_risk(
                    user_context.user_id,
                    RiskUpdateInput(risk_percent=fraction),
                )
                view = await menu.risk(user_context.user_id, callback_data.revision + 1)
            except (ApplicationError, ValueError):
                view = render_error("Это значение риска недоступно.", callback_data.revision + 1)
            await _open_callback_view(menu, bot, query, user_context, view)

    @router.message(StateFilter(RiskFlow.value))
    async def risk_value(
        message: Message,
        state: FSMContext,
        menu: MenuEngine,
        bot: Bot,
        application: ApplicationProtocol | None,
        user_context: UserContext,
    ) -> None:
        data = await state.get_data()
        field = str(data.get("risk_field", ""))
        try:
            values = _parse_risk_value(field, message.text or "")
            if application is None:
                raise ApplicationError("application protocol is not configured")
            await application.update_risk(user_context.user_id, values)
            await state.clear()
            await _send_dashboard_after_message(menu, bot, user_context)
        except (ApplicationError, ValueError):
            with contextlib.suppress(AiogramError):
                await message.answer("Значение не прошло проверку. Попробуйте ещё раз или /cancel.")

    @router.callback_query(MenuCallback.filter(F.action == MenuAction.ACTIVITY))
    async def activity(
        query: CallbackQuery,
        callback_data: MenuCallback,
        state: FSMContext,
        menu: MenuEngine,
        bot: Bot,
        user_context: UserContext,
    ) -> None:
        async with _callback_scope(
            query, callback_data, menu, user_context, state=state, clear_fsm=True
        ) as accepted:
            if accepted:
                await _open_callback_view(
                    menu,
                    bot,
                    query,
                    user_context,
                    await menu.activity(user_context.user_id, revision=callback_data.revision + 1),
                )

    @router.callback_query(MenuCallback.filter(F.action == MenuAction.PAGE))
    async def activity_page(
        query: CallbackQuery,
        callback_data: MenuCallback,
        state: FSMContext,
        menu: MenuEngine,
        bot: Bot,
        user_context: UserContext,
    ) -> None:
        async with _callback_scope(
            query, callback_data, menu, user_context, state=state, clear_fsm=True
        ) as accepted:
            if accepted:
                await _open_callback_view(
                    menu,
                    bot,
                    query,
                    user_context,
                    await menu.activity(
                        user_context.user_id,
                        page=max(0, callback_data.page),
                        revision=callback_data.revision + 1,
                    ),
                )

    @router.callback_query(MenuCallback.filter(F.action == MenuAction.NOTIFICATIONS))
    async def notifications(
        query: CallbackQuery,
        callback_data: MenuCallback,
        state: FSMContext,
        menu: MenuEngine,
        bot: Bot,
        user_context: UserContext,
    ) -> None:
        async with _callback_scope(
            query, callback_data, menu, user_context, state=state, clear_fsm=True
        ) as accepted:
            if accepted:
                await _open_callback_view(
                    menu,
                    bot,
                    query,
                    user_context,
                    await menu.notifications(user_context.user_id, callback_data.revision + 1),
                )

    @router.callback_query(MenuCallback.filter(F.action == MenuAction.NOTIFICATIONS_TOGGLE))
    async def notifications_toggle(
        query: CallbackQuery,
        callback_data: MenuCallback,
        state: FSMContext,
        menu: MenuEngine,
        bot: Bot,
        user_context: UserContext,
        application: ApplicationProtocol | None,
    ) -> None:
        async with _callback_scope(
            query, callback_data, menu, user_context, state=state, clear_fsm=True
        ) as accepted:
            if not accepted:
                return
            try:
                if application is None:
                    raise ApplicationError("application protocol is not configured")
                notif_settings = await application.notification_settings(user_context.user_id)
                await application.set_notifications(
                    user_context.user_id, not notif_settings.enabled
                )
                view = await menu.notifications(user_context.user_id, callback_data.revision + 1)
            except ApplicationError:
                view = render_error("Уведомления временно недоступны.", callback_data.revision + 1)
            await _open_callback_view(menu, bot, query, user_context, view)

    @router.callback_query(MenuCallback.filter(F.action == MenuAction.ACCOUNT))
    async def account(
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
            dto = DashboardDTO()
            if menu.application is not None:
                dto = await menu.application.dashboard(user_context.user_id)
            if dto.copy_state is CopyState.EMPTY or dto.account_id is None:
                await _open_callback_view(
                    menu,
                    bot,
                    query,
                    user_context,
                    await menu.dashboard(user_context.user_id, callback_data.revision + 1),
                )
                return
            await _open_callback_view(
                menu,
                bot,
                query,
                user_context,
                render_account(
                    dto,
                    callback_data.revision + 1,
                    direct_onboarding_enabled=settings.is_testnet,
                ),
            )

    @router.callback_query(MenuCallback.filter(F.action == MenuAction.PAUSE))
    async def pause(
        query: CallbackQuery,
        callback_data: MenuCallback,
        state: FSMContext,
        menu: MenuEngine,
        bot: Bot,
        user_context: UserContext,
        application: ApplicationProtocol | None,
    ) -> None:
        async with _callback_scope(
            query, callback_data, menu, user_context, state=state, clear_fsm=True
        ) as accepted:
            if not accepted:
                return
            try:
                if application is None:
                    raise ApplicationError("application protocol is not configured")
                await application.pause(user_context.user_id)
                view = await menu.dashboard(user_context.user_id, callback_data.revision + 1)
            except ApplicationError:
                view = render_error(
                    "Не удалось поставить копирование на паузу.", callback_data.revision + 1
                )
            await _open_callback_view(menu, bot, query, user_context, view)

    @router.callback_query(MenuCallback.filter(F.action.in_(set(_CONFIRMATION_ACTION_MAP))))
    async def request_confirmation(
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
                if application is None:
                    raise ApplicationError("application protocol is not configured")
                if callback_data.action in _ADMIN_CONFIRM_MENU_ACTIONS and not _admin_allowed(
                    user_context, settings
                ):
                    raise ApplicationError("admin access denied")
                action = _CONFIRMATION_ACTION_MAP[callback_data.action]
                confirmation = await application.begin_confirmation(user_context.user_id, action)
                message = query.message
                await confirmation_store.put(
                    confirmation,
                    user_id=user_context.user_id,
                    chat_id=message.chat.id if hasattr(message, "chat") else user_context.chat_id,
                    message_id=message.message_id if hasattr(message, "message_id") else None,
                )
                view = render_confirmation(confirmation, callback_data.revision + 1)
            except ApplicationError:
                view = render_error("Операция временно недоступна.", callback_data.revision + 1)
            await _open_callback_view(menu, bot, query, user_context, view)

    @router.callback_query(MenuCallback.filter(F.action == MenuAction.CONFIRM))
    async def confirm(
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
            message = query.message
            confirmation = await confirmation_store.consume(
                callback_data.token,
                user_id=user_context.user_id,
                chat_id=message.chat.id if hasattr(message, "chat") else user_context.chat_id,
                message_id=message.message_id if hasattr(message, "message_id") else None,
            )
            if confirmation is None or confirmation.action.value != callback_data.key:
                await _open_callback_view(
                    menu,
                    bot,
                    query,
                    user_context,
                    render_error(
                        "Подтверждение устарело. Откройте меню заново.", callback_data.revision + 1
                    ),
                )
                return
            try:
                if application is None:
                    raise ApplicationError("application protocol is not configured")
                admin_handler = _ADMIN_CONFIRM_HANDLERS.get(confirmation.action)
                if admin_handler is not None:
                    if not _admin_allowed(user_context, settings):
                        raise ApplicationError("admin access denied")
                    await admin_handler(application, user_context.user_id, confirmation)
                    view = await menu.admin(user_context.user_id, callback_data.revision + 1)
                else:
                    await application.confirm_action(user_context.user_id, confirmation)
                    view = await menu.dashboard(user_context.user_id, callback_data.revision + 1)
            except ApplicationError:
                view = render_error(
                    "Операция не выполнена. Проверьте статус.", callback_data.revision + 1
                )
            await _open_callback_view(menu, bot, query, user_context, view)

    return router


def _risk_prompt(field: str, revision: int) -> MenuView:
    if field != "risk":
        return render_error("Доступно только изменение риска на стоп.", revision)
    label = "риск на стоп в процентах (например, 1)"
    return render_prompt(f"Введите {label}.\nМожно отменить командой /cancel.", revision)


def _parse_risk_preset(key: str, page: int) -> Decimal:
    if key == "risk":
        if not 0 < page < 100:
            raise ValueError("invalid risk preset")
        return Decimal(page) / Decimal(100)
    if key.startswith("risk_"):
        raw = key.removeprefix("risk_")
        try:
            fraction = Decimal(raw)
        except InvalidOperation as exc:
            raise ValueError("invalid risk preset") from exc
        if not fraction.is_finite() or not Decimal(0) < fraction < Decimal(1):
            raise ValueError("invalid risk preset")
        return fraction
    raise ValueError("invalid risk preset")


def _parse_risk_value(field: str, raw: str) -> RiskUpdateInput:
    if field != "risk":
        raise ValueError("only risk percent can be changed")
    value_text = raw.strip().replace(",", ".").removesuffix("%").strip()
    if not value_text:
        raise ValueError("empty risk value")
    try:
        value = Decimal(value_text)
    except InvalidOperation as exc:
        raise ValueError("invalid risk value") from exc
    if not value.is_finite() or not 0 < value < 100:
        raise ValueError("percentage must be in (0, 100)")
    fraction = value / Decimal(100)
    return RiskUpdateInput(risk_percent=fraction)


async def _send_dashboard_after_message(
    menu: MenuEngine,
    bot: Bot,
    context: UserContext,
) -> None:
    await menu.open(
        bot,
        user_id=context.user_id,
        chat_id=context.chat_id,
        view=await menu.dashboard(context.user_id),
    )


__all__ = [
    "_ADMIN_CONFIRM_HANDLERS",
    "_parse_risk_preset",
    "_parse_risk_value",
    "create_settings_router",
]
