"""Follower dashboard settings, risk, activity, notifications, and confirmation router."""

from __future__ import annotations

import contextlib
from collections.abc import Awaitable, Callable
from decimal import Decimal, InvalidOperation
from typing import Any

from aiogram import Bot, Router
from aiogram.exceptions import AiogramError
from aiogram.filters import StateFilter
from aiogram.fsm.context import FSMContext
from aiogram.types import Message

from copytradeaster.application import models as m
from copytradeaster.telegram import menu as tg_menu
from copytradeaster.telegram.confirmations import SingleUseConfirmationStore
from copytradeaster.telegram.flow import RiskFlow
from copytradeaster.telegram.routers.common import (
    MenuCall,
    _admin_allowed,
    _open_view,
    register_menu_action,
)

_CONFIRMATION_ACTION_MAP: dict[tg_menu.MenuAction, m.ConfirmationAction] = {
    tg_menu.MenuAction.RESUME: m.ConfirmationAction.RESUME,
    tg_menu.MenuAction.DISCONNECT: m.ConfirmationAction.DISCONNECT,
    tg_menu.MenuAction.ADMIN_PAUSE: m.ConfirmationAction.GLOBAL_PAUSE,
    tg_menu.MenuAction.ADMIN_RESUME: m.ConfirmationAction.GLOBAL_RESUME,
    tg_menu.MenuAction.ADMIN_EMERGENCY: m.ConfirmationAction.GLOBAL_EMERGENCY,
}
_ADMIN_CONFIRM_MENU_ACTIONS = frozenset(
    {
        tg_menu.MenuAction.ADMIN_PAUSE,
        tg_menu.MenuAction.ADMIN_RESUME,
        tg_menu.MenuAction.ADMIN_EMERGENCY,
    }
)
_ADMIN_CONFIRM_HANDLERS: dict[
    m.ConfirmationAction,
    Callable[[m.ApplicationProtocol, int, m.Confirmation], Awaitable[Any]],
] = {
    m.ConfirmationAction.GLOBAL_PAUSE: lambda app, uid, conf: app.admin_pause(uid, conf),
    m.ConfirmationAction.GLOBAL_RESUME: lambda app, uid, conf: app.admin_resume(uid, conf),
    m.ConfirmationAction.GLOBAL_EMERGENCY: lambda app, uid, conf: app.admin_emergency(uid, conf),
}


def _confirm_target(call: MenuCall) -> tuple[int, int | None]:
    msg = call.query.message
    return (
        msg.chat.id if hasattr(msg, "chat") else call.ctx.chat_id,
        msg.message_id if hasattr(msg, "message_id") else None,
    )


def create_settings_router(confirmations: SingleUseConfirmationStore | None = None) -> Router:
    router = Router(name="telegram_settings")
    store = confirmations or SingleUseConfirmationStore()
    act = tg_menu.MenuAction

    async def _risk_edit(c: MenuCall) -> tg_menu.MenuView:
        if c.data.key != "risk":
            await c.state.clear()
            return tg_menu.render_error("Доступно только изменение риска на стоп.", c.rev)
        await c.state.update_data(risk_field=c.data.key)
        await c.state.set_state(RiskFlow.value)
        return tg_menu.render_prompt(
            "Введите риск на стоп в процентах (например, 1).\nМожно отменить командой /cancel.",
            c.rev,
        )

    async def _risk_preset(c: MenuCall) -> tg_menu.MenuView:
        frac = _parse_risk_preset(c.data.key, c.data.page)
        await c.require_app().update_risk(c.uid, m.RiskUpdateInput(risk_percent=frac))
        return await c.menu.risk(c.uid, c.rev)

    async def _notifications_toggle(c: MenuCall) -> tg_menu.MenuView:
        app = c.require_app()
        await app.set_notifications(c.uid, not (await app.notification_settings(c.uid)).enabled)
        return await c.menu.notifications(c.uid, c.rev)

    async def _account(c: MenuCall) -> tg_menu.MenuView:
        dto = await c.menu.application.dashboard(c.uid) if c.menu.application else m.DashboardDTO()
        if dto.copy_state is m.CopyState.EMPTY or dto.account_id is None:
            return await c.menu.dashboard(c.uid, c.rev)
        return tg_menu.render_account(
            dto, c.rev, direct_onboarding_enabled=bool(c.settings and c.settings.is_testnet)
        )

    async def _pause(c: MenuCall) -> tg_menu.MenuView:
        await c.require_app().pause(c.uid)
        return await c.menu.dashboard(c.uid, c.rev)

    async def _request_confirmation(c: MenuCall) -> tg_menu.MenuView:
        app = c.require_app()
        if c.data.action in _ADMIN_CONFIRM_MENU_ACTIONS and not _admin_allowed(c.ctx, c.settings):
            raise m.ApplicationError("admin access denied")
        conf = await app.begin_confirmation(c.uid, _CONFIRMATION_ACTION_MAP[c.data.action])
        chat_id, msg_id = _confirm_target(c)
        await store.put(conf, user_id=c.uid, chat_id=chat_id, message_id=msg_id)
        return tg_menu.render_confirmation(conf, c.rev)

    async def _confirm(c: MenuCall) -> tg_menu.MenuView:
        chat_id, msg_id = _confirm_target(c)
        conf = await store.consume(c.data.token, user_id=c.uid, chat_id=chat_id, message_id=msg_id)
        if conf is None or conf.action.value != c.data.key:
            return tg_menu.render_error("Подтверждение устарело. Откройте меню заново.", c.rev)
        app = c.require_app()
        if (admin_handler := _ADMIN_CONFIRM_HANDLERS.get(conf.action)) is not None:
            if not _admin_allowed(c.ctx, c.settings):
                raise m.ApplicationError("admin access denied")
            await admin_handler(app, c.uid, conf)
            return await c.menu.admin(c.uid, c.rev)
        await app.confirm_action(c.uid, conf)
        return await c.menu.dashboard(c.uid, c.rev)

    for action, fn, err in (
        (act.STATUS, lambda c: c.menu.status(c.uid, c.rev), None),
        (act.STATUS_REFRESH, lambda c: c.menu.status(c.uid, c.rev, refresh=True), None),
        (act.RISK, lambda c: c.menu.risk(c.uid, c.rev), None),
        (act.ACTIVITY, lambda c: c.menu.activity(c.uid, revision=c.rev), None),
        (act.PAGE, lambda c: c.menu.activity(c.uid, page=c.page, revision=c.rev), None),
        (act.NOTIFICATIONS, lambda c: c.menu.notifications(c.uid, c.rev), None),
        (act.NOTIFICATIONS_TOGGLE, _notifications_toggle, "Уведомления временно недоступны."),
        (act.ACCOUNT, _account, None),
        (act.PAUSE, _pause, "Не удалось поставить копирование на паузу."),
        (set(_CONFIRMATION_ACTION_MAP), _request_confirmation, "Операция временно недоступна."),
        (act.CONFIRM, _confirm, "Операция не выполнена. Проверьте статус."),
    ):
        register_menu_action(router, action, fn, error_text=err)

    register_menu_action(router, act.RISK_EDIT, _risk_edit, clear_fsm=False)
    register_menu_action(
        router,
        act.RISK_PRESET,
        _risk_preset,
        error_text="Это значение риска недоступно.",
        catch=(m.ApplicationError, ValueError),
    )

    @router.message(StateFilter(RiskFlow.value))
    async def risk_value(
        message: Message,
        state: FSMContext,
        menu: tg_menu.MenuEngine,
        bot: Bot,
        application: m.ApplicationProtocol | None,
        user_context: m.UserContext,
    ) -> None:
        field = str((await state.get_data()).get("risk_field", ""))
        try:
            values = _parse_risk_value(field, message.text or "")
            if application is None:
                raise m.ApplicationError("application protocol is not configured")
            await application.update_risk(user_context.user_id, values)
            await state.clear()
            await _open_view(menu, bot, user_context, await menu.dashboard(user_context.user_id))
        except (m.ApplicationError, ValueError):
            with contextlib.suppress(AiogramError):
                await message.answer("Значение не прошло проверку. Попробуйте ещё раз или /cancel.")

    return router


def _parse_risk_preset(key: str, page: int) -> Decimal:
    if key == "risk" and 0 < page < 100:
        return Decimal(page) / Decimal(100)
    if key.startswith("risk_"):
        try:
            frac = Decimal(key.removeprefix("risk_"))
        except InvalidOperation as exc:
            raise ValueError("invalid risk preset") from exc
        if frac.is_finite() and Decimal(0) < frac < Decimal(1):
            return frac
    raise ValueError("invalid risk preset")


def _parse_risk_value(field: str, raw: str) -> m.RiskUpdateInput:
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
    return m.RiskUpdateInput(risk_percent=value / Decimal(100))
