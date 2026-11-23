"""Finite-state input flows for direct testnet onboarding and risk/admin entry."""

from __future__ import annotations

import logging
import time
from datetime import UTC, datetime

from aiogram import Bot, F, Router
from aiogram.exceptions import TelegramBadRequest
from aiogram.filters import StateFilter
from aiogram.fsm.context import FSMContext
from aiogram.fsm.state import State, StatesGroup
from aiogram.types import CallbackQuery, Message

from copytradeaster.application.models import (
    ApplicationError,
    ApplicationProtocol,
    DirectCredentialsInput,
    OnboardingApplicationError,
    UserContext,
)
from copytradeaster.config import Settings
from copytradeaster.telegram.confirmations import SingleUseConfirmationStore
from copytradeaster.telegram.menu import (
    MenuAction,
    MenuCallback,
    MenuEngine,
    MenuSession,
    MenuView,
    _is_narrow_edit_failure,
    render_error,
    render_onboarding_error,
    render_onboarding_expired,
    render_onboarding_intro,
    render_prompt,
)

logger = logging.getLogger(__name__)
ONBOARDING_TTL_SECONDS = 15 * 60
_MAINNET_DIRECT_DENIED = (
    "Прямое подключение по приватному ключу доступно только в тестовой сети. "
    "В основной сети используйте Mini App."
)


class OnboardingFlow(StatesGroup):
    """Linear onboarding; the private key is intentionally not a state value."""

    consent = State()
    user_address = State()
    signer_address = State()
    private_key = State()
    checking = State()


class RiskFlow(StatesGroup):
    """Short risk editor; values are validated before leaving the state."""

    value = State()


class AdminUserFlow(StatesGroup):
    """One-step admin allow-list input; only a numeric Telegram ID is stored."""

    telegram_user_id = State()


def create_flow_router() -> Router:
    router = Router(name="telegram_onboarding")

    @router.callback_query(
        MenuCallback.filter(F.action.in_({MenuAction.CONNECT, MenuAction.REPLACE}))
    )
    async def connect_start(
        query: CallbackQuery,
        callback_data: MenuCallback,
        state: FSMContext,
        menu: MenuEngine,
        bot: Bot,
        user_context: UserContext,
        settings: Settings,
    ) -> None:
        from copytradeaster.telegram.routers.common import _callback_scope

        async with _callback_scope(query, callback_data, menu, user_context) as accepted:
            if not accepted:
                return
            await state.clear()
            if not settings.is_testnet:
                await _open_callback_view(
                    menu,
                    bot,
                    query,
                    user_context,
                    render_error(_MAINNET_DIRECT_DENIED, callback_data.revision + 1),
                    state=state,
                )
                return
            await state.set_state(OnboardingFlow.consent)
            replacing = callback_data.action is MenuAction.REPLACE
            await state.update_data(
                started_at=time.time(),
                onboarding_mode="replace" if replacing else "connect",
            )
            view = render_onboarding_intro(callback_data.revision + 1, replacement=replacing)
            await _open_callback_view(menu, bot, query, user_context, view, state=state)

    @router.callback_query(MenuCallback.filter(F.action == MenuAction.ONBOARDING_RETRY))
    async def onboarding_retry(
        query: CallbackQuery,
        callback_data: MenuCallback,
        state: FSMContext,
        menu: MenuEngine,
        bot: Bot,
        user_context: UserContext,
        settings: Settings,
    ) -> None:
        from copytradeaster.telegram.routers.common import _callback_scope

        async with _callback_scope(query, callback_data, menu, user_context) as accepted:
            if not accepted:
                return
            await state.clear()
            if not settings.is_testnet:
                await _open_callback_view(
                    menu,
                    bot,
                    query,
                    user_context,
                    render_error(_MAINNET_DIRECT_DENIED, callback_data.revision + 1),
                    state=state,
                )
                return
            await state.set_state(OnboardingFlow.consent)
            await state.update_data(
                started_at=time.time(),
                onboarding_mode=_onboarding_mode_from_callback(callback_data),
            )
            replacing = callback_data.key == "replace"
            message = query.message if isinstance(query.message, Message) else None
            if message is not None:
                await state.update_data(
                    anchor_chat_id=message.chat.id,
                    anchor_message_id=message.message_id,
                )
            await _render_fsm_anchor(
                menu,
                bot,
                user_context,
                state,
                render_onboarding_intro(callback_data.revision + 1, replacement=replacing),
                replace_card=True,
            )

    @router.callback_query(MenuCallback.filter(F.action == MenuAction.CONSENT))
    async def consent(
        query: CallbackQuery,
        callback_data: MenuCallback,
        state: FSMContext,
        menu: MenuEngine,
        bot: Bot,
        user_context: UserContext,
        settings: Settings,
    ) -> None:
        from copytradeaster.telegram.routers.common import _callback_scope

        async with _callback_scope(query, callback_data, menu, user_context) as accepted:
            if not accepted:
                return
            if not settings.is_testnet:
                await state.clear()
                await _open_callback_view(
                    menu,
                    bot,
                    query,
                    user_context,
                    render_error(_MAINNET_DIRECT_DENIED, callback_data.revision + 1),
                    state=state,
                )
                return
            if await _expired(state):
                data = await state.get_data()
                replacement = data.get("onboarding_mode") == "replace"
                await state.clear()
                await _open_callback_view(
                    menu,
                    bot,
                    query,
                    user_context,
                    render_onboarding_expired(
                        revision=callback_data.revision + 1,
                        replacement=replacement,
                    ),
                    state=state,
                )
                return
            await state.set_state(OnboardingFlow.user_address)
            view = render_prompt(
                "Шаг 1 из 3\n\nПришлите адрес обычного тестового кошелька — "
                "тот, что выбран в верхней панели Aster testnet.",
                callback_data.revision + 1,
            )
            await _render_fsm_anchor(menu, bot, user_context, state, view, replace_card=True)

    @router.message(StateFilter(OnboardingFlow.consent, OnboardingFlow.checking))
    async def onboarding_early_or_busy_input(
        message: Message,
        state: FSMContext,
        menu: MenuEngine,
        bot: Bot,
        user_context: UserContext,
    ) -> None:
        """Delete accidental early secret pastes during consent or checking."""
        await _delete_onboarding_input_best_effort(message)
        current = await state.get_state()
        if current == OnboardingFlow.consent.state:
            if await _expired(state):
                await _show_expired_recovery(menu, bot, user_context, state)
                return
            data = await state.get_data()
            replacing = data.get("onboarding_mode") == "replace"
            await _render_fsm_anchor(
                menu,
                bot,
                user_context,
                state,
                render_onboarding_intro(
                    await _state_revision(menu, user_context, state),
                    replacement=replacing,
                ),
            )

    @router.message(StateFilter(OnboardingFlow.user_address))
    async def user_address(
        message: Message,
        state: FSMContext,
        menu: MenuEngine,
        bot: Bot,
        user_context: UserContext,
    ) -> None:
        await _delete_onboarding_input_best_effort(message)
        if await _expired(state):
            await _show_expired_recovery(menu, bot, user_context, state)
            return
        value = _text_value(message)
        if not value:
            await _render_fsm_anchor(
                menu,
                bot,
                user_context,
                state,
                render_prompt(
                    "Адрес обычного тестового кошелька не распознан. "
                    "Пришлите его ещё раз или нажмите /cancel.",
                    await _state_revision(menu, user_context, state),
                ),
            )
            return
        await state.update_data(user_address=value)
        await state.set_state(OnboardingFlow.signer_address)
        await _render_fsm_anchor(
            menu,
            bot,
            user_context,
            state,
            render_prompt(
                "Шаг 2 из 3\n\nПришлите API wallet address — значение "
                "со страницы Aster API Wallet.",
                await _state_revision(menu, user_context, state),
            ),
            replace_card=True,
        )

    @router.message(StateFilter(OnboardingFlow.signer_address))
    async def signer_address(
        message: Message,
        state: FSMContext,
        menu: MenuEngine,
        bot: Bot,
        user_context: UserContext,
    ) -> None:
        await _delete_onboarding_input_best_effort(message)
        if await _expired(state):
            await _show_expired_recovery(menu, bot, user_context, state)
            return
        value = _text_value(message)
        if not value:
            await _render_fsm_anchor(
                menu,
                bot,
                user_context,
                state,
                render_prompt(
                    "API wallet address не распознан. Пришлите его ещё раз или нажмите /cancel.",
                    await _state_revision(menu, user_context, state),
                ),
            )
            return
        await state.update_data(signer_address=value)
        await state.set_state(OnboardingFlow.private_key)
        await _render_fsm_anchor(
            menu,
            bot,
            user_context,
            state,
            render_prompt(
                "Шаг 3 из 3\n\nПришлите private key, показанный под API wallet address, "
                "отдельным сообщением. Бот удалит его сразу после получения, до обращения к Aster.",
                await _state_revision(menu, user_context, state),
            ),
            replace_card=True,
        )

    @router.message(StateFilter(OnboardingFlow.private_key))
    async def signer_private_key(
        message: Message,
        state: FSMContext,
        menu: MenuEngine,
        bot: Bot,
        user_context: UserContext,
        application: ApplicationProtocol | None,
    ) -> None:
        await _delete_onboarding_input_best_effort(message)
        if await _expired(state):
            await _show_expired_recovery(menu, bot, user_context, state)
            return
        key = _text_value(message)
        if not key:
            await _render_fsm_anchor(
                menu,
                bot,
                user_context,
                state,
                render_prompt(
                    "private key не распознан. Пришлите его ещё раз или нажмите /cancel.",
                    await _state_revision(menu, user_context, state),
                ),
            )
            return

        await state.set_state(OnboardingFlow.checking)
        await _render_fsm_anchor(
            menu,
            bot,
            user_context,
            state,
            render_prompt(
                "Проверяем подключение…",
                await _state_revision(menu, user_context, state),
            ),
        )
        data = await state.get_data()
        replacement_mode = data.get("onboarding_mode") == "replace"
        try:
            if application is None:
                raise ApplicationError("application protocol is not configured")
            credentials = DirectCredentialsInput(
                user_address=str(data.get("user_address", "")),
                signer_address=str(data.get("signer_address", "")),
                signer_private_key=key,
            )
            if replacement_mode:
                await application.replace_direct(user_context.user_id, credentials)
            else:
                await application.connect_direct(user_context.user_id, credentials)
            revision = await _state_revision(menu, user_context, state)
            view = await menu.dashboard(user_context.user_id, revision=revision)
            await _render_fsm_anchor(menu, bot, user_context, state, view)
        except OnboardingApplicationError as exc:
            revision = await _state_revision(menu, user_context, state)
            await _render_fsm_anchor(
                menu,
                bot,
                user_context,
                state,
                render_onboarding_error(
                    exc.code,
                    revision=revision,
                    replacement=replacement_mode,
                ),
            )
        except ApplicationError:
            revision = await _state_revision(menu, user_context, state)
            await _render_fsm_anchor(
                menu,
                bot,
                user_context,
                state,
                render_onboarding_error(
                    None,
                    revision=revision,
                    replacement=replacement_mode,
                ),
            )
        except Exception as exc:  # noqa: BLE001 - never leave card stuck on "Проверяем..."
            logger.warning("direct onboarding failed unexpectedly (%s)", type(exc).__name__)
            revision = await _state_revision(menu, user_context, state)
            await _render_fsm_anchor(
                menu,
                bot,
                user_context,
                state,
                render_onboarding_error(
                    None,
                    revision=revision,
                    replacement=replacement_mode,
                ),
            )
        finally:
            # The key is never written to FSM data; clear all onboarding data
            # after the application boundary returns or fails.
            key = ""
            await state.clear()

    return router


def _onboarding_mode_from_callback(callback_data: MenuCallback) -> str:
    return "replace" if callback_data.key == "replace" else "connect"


def _text_value(message: Message) -> str:
    return (message.text or "").strip()


async def _delete_onboarding_input_best_effort(message: Message) -> bool:
    """Delete any credential-flow input without ever logging its contents."""
    try:
        await message.delete()
    except Exception as exc:  # noqa: BLE001 - Telegram/network errors are best effort here.
        logger.warning("onboarding input deletion failed (%s)", type(exc).__name__)
        return False
    return True


async def _delete_onboarding_prompt_best_effort(
    bot: Bot,
    *,
    chat_id: int,
    message_id: int,
) -> bool:
    """Retire a stale onboarding card; callers provide an edit fallback."""
    try:
        await bot.delete_message(chat_id=chat_id, message_id=message_id)
    except Exception as exc:  # noqa: BLE001 - deletion must not break onboarding.
        logger.warning("onboarding prompt deletion failed (%s)", type(exc).__name__)
        return False
    return True


async def _expired(state: FSMContext) -> bool:
    data = await state.get_data()
    started_at = data.get("started_at")
    return (
        not isinstance(started_at, (int, float))
        or time.time() - started_at > ONBOARDING_TTL_SECONDS
    )


async def _show_expired_recovery(
    menu: MenuEngine,
    bot: Bot,
    context: UserContext,
    state: FSMContext,
) -> None:
    """Replace the stale onboarding card, then clear the expired FSM."""
    data = await state.get_data()
    replacement = data.get("onboarding_mode") == "replace"
    revision = await _state_revision(menu, context, state)
    try:
        await _render_fsm_anchor(
            menu,
            bot,
            context,
            state,
            render_onboarding_expired(revision=revision, replacement=replacement),
        )
    finally:
        await state.clear()


async def _forget_anchor(
    state: FSMContext,
    *,
    chat_id: int,
    message_id: int,
) -> None:
    """Remove a retired anchor from FSM without touching onboarding values."""
    data = await state.get_data()
    if data.get("anchor_message_id") != message_id:
        return
    if int(data.get("anchor_chat_id", chat_id)) != chat_id:
        return
    data.pop("anchor_chat_id", None)
    data.pop("anchor_message_id", None)
    await state.set_data(data)


async def _open_callback_view(
    menu: MenuEngine,
    bot: Bot,
    query: CallbackQuery,
    context: UserContext,
    view: MenuView,
    *,
    state: FSMContext,
) -> None:
    message = query.message if isinstance(query.message, Message) else None
    result = await menu.open(
        bot,
        user_id=context.user_id,
        chat_id=context.chat_id,
        view=view,
        message=message,
        query=query,
    )
    if isinstance(result, Message):
        await state.update_data(anchor_chat_id=result.chat.id, anchor_message_id=result.message_id)
    elif message is not None:
        await state.update_data(
            anchor_chat_id=message.chat.id, anchor_message_id=message.message_id
        )


async def _state_revision(menu: MenuEngine, context: UserContext, state: FSMContext) -> int:
    data = await state.get_data()
    message_id = data.get("anchor_message_id")
    if not isinstance(message_id, int):
        return 0
    session = await menu.sessions.get(
        context.user_id,
        int(data.get("anchor_chat_id", context.chat_id)),
        message_id,
    )
    return session.revision + 1 if session is not None else 0


async def _remember_session(
    menu: MenuEngine,
    *,
    user_id: int,
    chat_id: int,
    message_id: int,
    view: MenuView,
) -> None:
    await menu.sessions.remember(
        MenuSession(
            user_id=user_id,
            chat_id=chat_id,
            message_id=message_id,
            screen=view.screen,
            revision=view.revision,
            updated_at=datetime.now(UTC),
        )
    )


async def _render_fsm_anchor(
    menu: MenuEngine,
    bot: Bot,
    context: UserContext,
    state: FSMContext,
    view: MenuView,
    *,
    replace_card: bool = False,
) -> None:
    """Update or replace the FSM anchor card through one single-anchor code path."""
    data = await state.get_data()
    chat_id = int(data.get("anchor_chat_id", context.chat_id))
    message_id = data.get("anchor_message_id")
    if isinstance(message_id, int):
        if replace_card and await _delete_onboarding_prompt_best_effort(
            bot,
            chat_id=chat_id,
            message_id=message_id,
        ):
            await menu.sessions.invalidate(context.user_id, chat_id, message_id)
            await _forget_anchor(state, chat_id=chat_id, message_id=message_id)
        else:
            try:
                await bot.edit_message_text(
                    chat_id=chat_id,
                    message_id=message_id,
                    text=view.text,
                    reply_markup=view.markup,
                    parse_mode=None,
                )
            except TelegramBadRequest as exc:
                lowered = str(exc).lower()
                if "message is not modified" in lowered:
                    await _remember_session(
                        menu,
                        user_id=context.user_id,
                        chat_id=chat_id,
                        message_id=message_id,
                        view=view,
                    )
                    return
                if not _is_narrow_edit_failure(exc):
                    raise
                await menu.sessions.invalidate(context.user_id, chat_id, message_id)
                await _forget_anchor(state, chat_id=chat_id, message_id=message_id)
            else:
                await _remember_session(
                    menu,
                    user_id=context.user_id,
                    chat_id=chat_id,
                    message_id=message_id,
                    view=view,
                )
                return

    sent = await bot.send_message(
        chat_id=chat_id,
        text=view.text,
        reply_markup=view.markup,
        parse_mode=None,
    )
    if isinstance(sent, Message):
        await state.update_data(anchor_chat_id=sent.chat.id, anchor_message_id=sent.message_id)
        await _remember_session(
            menu,
            user_id=context.user_id,
            chat_id=sent.chat.id,
            message_id=sent.message_id,
            view=view,
        )


__all__ = [
    "ONBOARDING_TTL_SECONDS",
    "AdminUserFlow",
    "OnboardingFlow",
    "RiskFlow",
    "SingleUseConfirmationStore",
    "create_flow_router",
]
