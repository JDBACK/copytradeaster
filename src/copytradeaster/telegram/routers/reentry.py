"""Telegram callback router for ADR 0004 operator Re-Entry Prompts."""

from __future__ import annotations

import contextlib
from enum import StrEnum
from typing import Any

from aiogram import Bot, Router
from aiogram.exceptions import AiogramError
from aiogram.filters import Command
from aiogram.filters.callback_data import CallbackData
from aiogram.fsm.context import FSMContext
from aiogram.types import CallbackQuery, Message

from copytradeaster.application.models import (
    ApplicationError,
    AuthorizationError,
    ConfirmationExpiredError,
    GlobalEmergencyActiveError,
    GlobalPauseActiveError,
    StaleOperationError,
    UserContext,
)
from copytradeaster.notifications.trade_cards import (
    format_reentry_decision,
    format_reentry_prompt,
)
from copytradeaster.notifications.worker import reentry_keyboard
from copytradeaster.telegram.confirmations import validate_reentry_token


class ReentryAction(StrEnum):
    CONFIRM = "confirm"
    SKIP = "skip"


class ReentryCallback(CallbackData, prefix="reentry", sep=":"):
    """Compact callback data for Re-Entry Prompt buttons: ``reentry:{confirm|skip}:{token}``."""

    action: ReentryAction
    token: str


def reentry_callback_bytes(callback: ReentryCallback) -> int:
    """Return exact UTF-8 byte length of a packed Re-Entry callback."""
    return len(callback.pack().encode("utf-8"))


async def _edit_reentry_message(bot: Bot, query: CallbackQuery, text: str) -> None:
    message = query.message
    if not isinstance(message, Message):
        return
    with contextlib.suppress(AiogramError):
        await bot.edit_message_text(
            chat_id=message.chat.id,
            message_id=message.message_id,
            text=text,
            parse_mode=None,
            reply_markup=None,
        )


def create_reentry_router() -> Router:
    """Create the Telegram router for ``/reentry`` and ``reentry:{confirm|skip}:<t>``."""
    router = Router(name="telegram_reentry")

    @router.message(Command("reentry"))
    async def handle_reentry_command(
        message: Message,
        state: FSMContext,
        user_context: UserContext,
        application: Any | None,
    ) -> None:
        await state.clear()
        if application is None:
            await message.answer("⚠️ Операция перезахода временно недоступна.")
            return
        lister = getattr(application, "list_reentry_prompts", None)
        if not callable(lister):
            await message.answer("⚠️ Операция перезахода временно недоступна.")
            return
        try:
            candidates = await lister(user_context.user_id)
        except AuthorizationError:
            await message.answer("⛔ Нет прав для просмотра перезаходов.")
            return
        except ApplicationError:
            await message.answer("⚠️ Не удалось получить список позиций для перезахода.")
            return
        if not candidates:
            await message.answer("✅ Нет заблокированных позиций, ожидающих перезахода.")
            return
        for item in candidates:
            text = format_reentry_prompt(
                symbol=item.symbol,
                pos_side=item.pos_side,
                cause=item.cause,
                leader_entry=item.leader_entry,
                leader_sl=item.leader_sl,
                leader_tp=item.leader_tp,
                deposit_share=item.deposit_share,
                sl_valid=item.sl_valid,
            )
            await message.answer(text, reply_markup=reentry_keyboard(item.token))

    @router.callback_query(ReentryCallback.filter())
    async def handle_reentry_callback(
        query: CallbackQuery,
        callback_data: ReentryCallback,
        state: FSMContext,
        bot: Bot,
        user_context: UserContext,
        application: Any | None,
    ) -> None:
        await state.clear()
        token = validate_reentry_token(callback_data.token)
        if token is None:
            await _edit_reentry_message(
                bot, query, "⏳ Запрос перезахода устарел или уже использован."
            )
            return
        if application is None:
            await _edit_reentry_message(bot, query, "⚠️ Операция перезахода временно недоступна.")
            return

        method_name = (
            "confirm_reentry" if callback_data.action is ReentryAction.CONFIRM else "skip_reentry"
        )
        handler = getattr(application, method_name, None)
        if not callable(handler):
            await _edit_reentry_message(bot, query, "⚠️ Операция перезахода временно недоступна.")
            return

        try:
            decision = await handler(user_context.user_id, token)
        except AuthorizationError:
            await _edit_reentry_message(bot, query, "⛔ Нет прав для этого запроса перезахода.")
            return
        except ConfirmationExpiredError:
            await _edit_reentry_message(
                bot, query, "⏳ Запрос перезахода устарел или уже использован."
            )
            return
        except (GlobalEmergencyActiveError, GlobalPauseActiveError):
            await _edit_reentry_message(
                bot, query, "⏸ Перезаход недоступен: копирование глобально приостановлено."
            )
            return
        except StaleOperationError:
            await _edit_reentry_message(
                bot,
                query,
                "ℹ️ Перезаход недоступен: позиция лидера уже закрыта или копирование на паузе.",
            )
            return
        except ApplicationError:
            await _edit_reentry_message(
                bot, query, "⚠️ Не удалось обработать перезаход. Проверьте статус в /menu."
            )
            return

        result_text = format_reentry_decision(
            decision=str(getattr(decision, "decision", callback_data.action.value)),
            symbol=str(getattr(decision, "symbol", "")),
            pos_side=getattr(decision, "pos_side", None),
        )
        await _edit_reentry_message(bot, query, result_text)

    return router


__all__ = [
    "ReentryAction",
    "ReentryCallback",
    "create_reentry_router",
    "reentry_callback_bytes",
]
