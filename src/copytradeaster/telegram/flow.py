"""Finite-state input flows for direct testnet onboarding and risk/admin entry."""

from __future__ import annotations

import logging
import time
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any

from aiogram import Bot, F, Router
from aiogram.exceptions import TelegramBadRequest
from aiogram.filters import StateFilter
from aiogram.fsm.context import FSMContext
from aiogram.fsm.state import State, StatesGroup
from aiogram.types import CallbackQuery, Message

from copytradeaster.application import models as m
from copytradeaster.config import Settings
from copytradeaster.onboarding.errors import OnboardingErrorCode
from copytradeaster.telegram import menu as tg_menu
from copytradeaster.telegram.confirmations import (
    SingleUseConfirmationStore as SingleUseConfirmationStore,
)

logger = logging.getLogger(__name__)
ONBOARDING_TTL_SECONDS = 15 * 60
_MAINNET_DIRECT_DENIED = (
    "Прямое подключение по приватному ключу доступно только в тестовой сети. "
    "В основной сети используйте Mini App."
)


class OnboardingFlow(StatesGroup):
    """Linear onboarding; the private key is intentionally not stored in FSM state."""

    consent = State()
    user_address = State()
    signer_address = State()
    private_key = State()
    checking = State()


class RiskFlow(StatesGroup):
    value = State()


class AdminUserFlow(StatesGroup):
    telegram_user_id = State()


_TEXT_STEPS: dict[str | None, tuple[str, State, str, str]] = {
    OnboardingFlow.user_address.state: (
        "user_address",
        OnboardingFlow.signer_address,
        "Адрес обычного тестового кошелька не распознан. Пришлите его ещё раз или нажмите /cancel.",
        "Шаг 2 из 3\n\nПришлите API wallet address — значение со страницы Aster API Wallet.",
    ),
    OnboardingFlow.signer_address.state: (
        "signer_address",
        OnboardingFlow.private_key,
        "API wallet address не распознан. Пришлите его ещё раз или нажмите /cancel.",
        "Шаг 3 из 3\n\nПришлите private key, показанный под API wallet address, "
        "отдельным сообщением. Бот удалит его сразу после получения, до обращения к Aster.",
    ),
}


async def _delete_best_effort(action: Callable[[], Awaitable[Any]], label: str) -> bool:
    try:
        await action()
    except Exception as exc:
        logger.warning("%s deletion failed (%s)", label, type(exc).__name__)
        return False
    return True


@dataclass(slots=True)
class _FlowCtx:
    menu: tg_menu.MenuEngine
    bot: Bot
    ctx: m.UserContext
    state: FSMContext

    async def next_rev(self) -> int:
        data = await self.state.get_data()
        if not isinstance(msg_id := data.get("anchor_message_id"), int):
            return 0
        chat_id = int(data.get("anchor_chat_id", self.ctx.chat_id))
        s = await self.menu.sessions.get(self.ctx.user_id, chat_id, msg_id)
        return s.revision + 1 if s is not None else 0

    async def expired(self) -> bool:
        t0 = (await self.state.get_data()).get("started_at")
        return not isinstance(t0, (int, float)) or time.time() - t0 > ONBOARDING_TTL_SECONDS

    async def remember(self, chat_id: int, msg_id: int, view: tg_menu.MenuView) -> None:
        s = tg_menu.MenuSession(
            self.ctx.user_id, chat_id, msg_id, view.screen, view.revision, datetime.now(UTC)
        )
        await self.menu.sessions.remember(s)

    async def retire(self, chat_id: int, msg_id: int) -> None:
        await self.menu.sessions.invalidate(self.ctx.user_id, chat_id, msg_id)
        data = await self.state.get_data()
        if (
            data.get("anchor_message_id") == msg_id
            and int(data.get("anchor_chat_id", chat_id)) == chat_id
        ):
            data.pop("anchor_chat_id", None)
            data.pop("anchor_message_id", None)
            await self.state.set_data(data)

    async def save_anchor(self, msg: Message) -> None:
        await self.state.update_data(anchor_chat_id=msg.chat.id, anchor_message_id=msg.message_id)

    async def open_cb(self, query: CallbackQuery, view: tg_menu.MenuView) -> None:
        msg = query.message if isinstance(query.message, Message) else None
        res = await self.menu.open(
            self.bot,
            user_id=self.ctx.user_id,
            chat_id=self.ctx.chat_id,
            view=view,
            message=msg,
            query=query,
        )
        if (t := res if isinstance(res, Message) else msg) is not None:
            await self.save_anchor(t)

    async def show_expired(self) -> None:
        replacing = (await self.state.get_data()).get("onboarding_mode") == "replace"
        try:
            view = tg_menu.render_onboarding_expired(
                revision=await self.next_rev(), replacement=replacing
            )
            await self.render(view)
        finally:
            await self.state.clear()

    async def render(self, view: tg_menu.MenuView, *, replace_card: bool = False) -> None:
        data = await self.state.get_data()
        cid = int(data.get("anchor_chat_id", self.ctx.chat_id))
        kw = {"text": view.text, "reply_markup": view.markup, "parse_mode": None}
        if isinstance(mid := data.get("anchor_message_id"), int):
            if replace_card and await _delete_best_effort(
                lambda: self.bot.delete_message(chat_id=cid, message_id=mid), "onboarding prompt"
            ):
                await self.retire(cid, mid)
            else:
                try:
                    await self.bot.edit_message_text(chat_id=cid, message_id=mid, **kw)
                    edited = True
                except TelegramBadRequest as exc:
                    if "message is not modified" in str(exc).lower():
                        edited = True
                    elif tg_menu._is_narrow_edit_failure(exc):
                        await self.retire(cid, mid)
                        edited = False
                    else:
                        raise
                if edited:
                    await self.remember(cid, mid, view)
                    return
        sent = await self.bot.send_message(chat_id=cid, **kw)
        if isinstance(sent, Message):
            await self.save_anchor(sent)
            await self.remember(sent.chat.id, sent.message_id, view)

    async def handle_private_key(self, app: m.ApplicationProtocol | None, key: str) -> None:
        if not key:
            msg = "private key не распознан. Пришлите его ещё раз или нажмите /cancel."
            await self.render(tg_menu.render_prompt(msg, await self.next_rev()))
            return
        await self.state.set_state(OnboardingFlow.checking)
        await self.render(tg_menu.render_prompt("Проверяем подключение…", await self.next_rev()))
        data = await self.state.get_data()
        replacing = data.get("onboarding_mode") == "replace"
        try:
            err_code: OnboardingErrorCode | None = None
            failed = False
            try:
                if app is None:
                    raise m.ApplicationError("application protocol is not configured")
                creds = m.DirectCredentialsInput(
                    user_address=str(data.get("user_address", "")),
                    signer_address=str(data.get("signer_address", "")),
                    signer_private_key=key,
                )
                await (app.replace_direct if replacing else app.connect_direct)(
                    self.ctx.user_id, creds
                )
                await self.render(
                    await self.menu.dashboard(self.ctx.user_id, revision=await self.next_rev())
                )
            except m.OnboardingApplicationError as exc:
                err_code, failed = exc.code, True
            except m.ApplicationError:
                failed = True
            except Exception as exc:
                logger.warning("direct onboarding failed unexpectedly (%s)", type(exc).__name__)
                failed = True
            if failed:
                view = tg_menu.render_onboarding_error(
                    err_code, revision=await self.next_rev(), replacement=replacing
                )
                await self.render(view)
        finally:
            key = ""
            await self.state.clear()


def create_flow_router() -> Router:
    from copytradeaster.telegram.routers.common import _callback_scope

    router = Router(name="telegram_onboarding")
    act = tg_menu.MenuAction
    cb_actions = {act.CONNECT, act.REPLACE, act.ONBOARDING_RETRY, act.CONSENT}

    @router.callback_query(tg_menu.MenuCallback.filter(F.action.in_(cb_actions)))
    async def onboarding_callback(
        query: CallbackQuery,
        callback_data: tg_menu.MenuCallback,
        state: FSMContext,
        menu: tg_menu.MenuEngine,
        bot: Bot,
        user_context: m.UserContext,
        settings: Settings,
    ) -> None:
        async with _callback_scope(query, callback_data, menu, user_context) as accepted:
            if not accepted:
                return
            flow, rev = _FlowCtx(menu, bot, user_context, state), callback_data.revision + 1
            if not settings.is_testnet:
                await state.clear()
                await flow.open_cb(query, tg_menu.render_error(_MAINNET_DIRECT_DENIED, rev))
                return
            if callback_data.action is act.CONSENT:
                if await flow.expired():
                    replacing = (await state.get_data()).get("onboarding_mode") == "replace"
                    await state.clear()
                    await flow.open_cb(
                        query, tg_menu.render_onboarding_expired(rev, replacement=replacing)
                    )
                    return
                await state.set_state(OnboardingFlow.user_address)
                prompt = (
                    "Шаг 1 из 3\n\nПришлите адрес обычного тестового кошелька — "
                    "тот, что выбран в верхней панели Aster testnet."
                )
                await flow.render(tg_menu.render_prompt(prompt, rev), replace_card=True)
                return
            await state.clear()
            is_retry = callback_data.action is act.ONBOARDING_RETRY
            replacing = (
                callback_data.key == "replace" if is_retry else callback_data.action is act.REPLACE
            )
            await state.set_state(OnboardingFlow.consent)
            await state.update_data(
                started_at=time.time(), onboarding_mode="replace" if replacing else "connect"
            )
            view = tg_menu.render_onboarding_intro(rev, replacement=replacing)
            if not is_retry:
                await flow.open_cb(query, view)
                return
            if isinstance(msg := query.message, Message):
                await flow.save_anchor(msg)
            await flow.render(view, replace_card=True)

    @router.message(StateFilter(OnboardingFlow))
    async def onboarding_input(
        message: Message,
        state: FSMContext,
        menu: tg_menu.MenuEngine,
        bot: Bot,
        user_context: m.UserContext,
        application: m.ApplicationProtocol | None = None,
    ) -> None:
        await _delete_best_effort(message.delete, "onboarding input")
        if (current := await state.get_state()) == OnboardingFlow.checking.state:
            return
        flow = _FlowCtx(menu, bot, user_context, state)
        if await flow.expired():
            await flow.show_expired()
            return
        if current == OnboardingFlow.consent.state:
            replacing = (await state.get_data()).get("onboarding_mode") == "replace"
            await flow.render(
                tg_menu.render_onboarding_intro(await flow.next_rev(), replacement=replacing)
            )
            return
        value = (message.text or "").strip()
        if (step := _TEXT_STEPS.get(current)) is not None:
            field_name, next_state, invalid_text, next_prompt = step
            if not value:
                await flow.render(tg_menu.render_prompt(invalid_text, await flow.next_rev()))
                return
            await state.update_data(**{field_name: value})
            await state.set_state(next_state)
            await flow.render(
                tg_menu.render_prompt(next_prompt, await flow.next_rev()), replace_card=True
            )
            return
        if current == OnboardingFlow.private_key.state:
            await flow.handle_private_key(application, value)

    return router
