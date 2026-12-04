"""Telegram runtime assembly and bounded polling lifecycle."""

from __future__ import annotations

import asyncio
import contextlib
import logging
from dataclasses import dataclass, field
from typing import Any

from aiogram import Bot, Dispatcher, Router
from aiogram import types as tg
from aiogram.client.default import DefaultBotProperties
from aiogram.exceptions import AiogramError
from aiogram.fsm.context import FSMContext
from aiogram.fsm.storage.memory import MemoryStorage, SimpleEventIsolation

from copytradeaster.application.models import ApplicationProtocol, UserContext
from copytradeaster.config import Settings
from copytradeaster.telegram import middleware as mw
from copytradeaster.telegram import routers as rt
from copytradeaster.telegram.access import AdminAlertThrottler, CaptchaChallengeStore
from copytradeaster.telegram.confirmations import SingleUseConfirmationStore
from copytradeaster.telegram.flow import create_flow_router
from copytradeaster.telegram.menu import MenuEngine, MenuSessionStore
from copytradeaster.telegram.middleware import BoundedTaskTracker as BoundedTaskTracker
from copytradeaster.telegram.routers.common import _open_view

logger = logging.getLogger(__name__)
_BOT_COMMANDS = [
    tg.BotCommand(command="start", description="Запустить бота"),
    tg.BotCommand(command="menu", description="Открыть меню"),
    tg.BotCommand(command="reentry", description="Перезаход после стопа"),
    tg.BotCommand(command="cancel", description="Отменить ввод"),
    tg.BotCommand(command="help", description="Помощь"),
]


def create_bot(settings: Settings) -> Bot:
    """Create a Bot with safe plain-text defaults and no token logging."""
    return Bot(
        token=settings.telegram_token_value(),
        default=DefaultBotProperties(parse_mode=None, protect_content=True),
    )


def create_dispatcher(
    settings: Settings,
    application: ApplicationProtocol | None = None,
    *,
    task_tracker: BoundedTaskTracker | None = None,
    menu: MenuEngine | None = None,
    allow_test_only_application: bool = False,
) -> Dispatcher:
    """Compose the private-chat dispatcher without importing trading services."""
    if application is None and not allow_test_only_application:
        raise ValueError("Telegram dispatcher requires an application protocol")
    if settings.testnet_ip_whitelist_override:
        logger.warning("testnet IP whitelist override is enabled for this Telegram runtime")
    tracker = task_tracker or BoundedTaskTracker(settings.telegram_tasks_concurrency_limit)
    url = settings.miniapp_public_url if settings.miniapp_enabled else None
    menu_engine = menu or MenuEngine(
        application,
        MenuSessionStore(),
        admin_ids=frozenset(settings.telegram_admin_ids),
        miniapp_public_url=url,
        direct_onboarding_enabled=settings.is_testnet,
    )
    captcha, confirmations = CaptchaChallengeStore(), SingleUseConfirmationStore()
    dp = Dispatcher(
        storage=MemoryStorage(),
        events_isolation=SimpleEventIsolation(),
        application=application,
        menu=menu_engine,
        task_tracker=tracker,
        confirmations=confirmations,
        access_captcha=captcha,
        settings=settings,
    )
    # aiogram registers FSM middleware by default; answer callbacks before FSM locks run.
    dp.update.outer_middleware.unregister(dp.fsm)
    dp.update.outer_middleware(mw.CallbackAnswerMiddleware())
    dp.update.outer_middleware(dp.fsm)
    # reentry precedes common so common's StateFilter(None) catch-all never swallows /reentry;
    # common precedes FSM routers so escape commands preempt StateFilter handlers.
    for router in (
        rt.create_access_router(captcha, alert_throttler=AdminAlertThrottler()),
        rt.create_reentry_router(),
        rt.create_common_router(),
        create_flow_router(),
        rt.create_settings_router(confirmations),
        rt.create_admin_router(),
        _create_fallback_router(),
    ):
        dp.include_router(router)
    task_mw, auth_mw = (
        mw.TelegramTaskMiddleware(tracker),
        mw.PrivateChatAuthorizationMiddleware(application),
    )
    for observer in (dp.message, dp.callback_query):
        observer.outer_middleware(task_mw)
        observer.outer_middleware(auth_mw)
    dp.errors.register(_safe_error_handler)
    return dp


def _create_fallback_router() -> Router:
    router = Router(name="telegram_fallback")

    @router.callback_query()
    async def malformed_callback(
        query: tg.CallbackQuery,
        state: FSMContext,
        menu: MenuEngine,
        bot: Bot,
        user_context: UserContext,
    ) -> None:
        await state.clear()
        uid = user_context.user_id
        if isinstance(msg := query.message, tg.Message):
            async with menu.sessions.serialized(uid, msg.chat.id, msg.message_id):
                s = await menu.sessions.get(uid, msg.chat.id, msg.message_id)
                view = await menu.dashboard(uid, revision=s.revision + 1 if s else 0)
                await _open_view(menu, bot, user_context, view, query)
            return
        await _open_view(menu, bot, user_context, await menu.dashboard(uid, revision=0), query)

    return router


async def _safe_error_handler(event: tg.ErrorEvent, bot: Bot, **_: Any) -> None:
    del bot
    logger.error("telegram handler failed (%s)", type(event.exception).__name__)
    if (
        not isinstance(event.update.callback_query, tg.CallbackQuery)
        and isinstance(msg := event.update.message, tg.Message)
        and msg.chat.type == "private"
    ):
        with contextlib.suppress(AiogramError):
            await msg.answer("Временная ошибка. Попробуйте /menu ещё раз.")


def normalize_webapp_url(url: str | None) -> str | None:
    if not (cleaned := (url or "").strip()):
        return None
    root = cleaned.rstrip("/")
    return f"{root}/" if root.endswith("/miniapp") else f"{root}/miniapp/"


def _menu_button(web_app_url: str | None) -> tg.MenuButtonWebApp | tg.MenuButtonCommands:
    url = normalize_webapp_url(web_app_url)
    return (
        tg.MenuButtonWebApp(text="ASTER COPY", web_app=tg.WebAppInfo(url=url))
        if url
        else tg.MenuButtonCommands()
    )


async def register_commands(bot: Bot, *, web_app_url: str | None = None) -> None:
    await bot.set_my_commands(_BOT_COMMANDS, scope=tg.BotCommandScopeAllPrivateChats())
    await bot.set_chat_menu_button(menu_button=_menu_button(web_app_url))


async def install_admin_webapp_buttons(bot: Bot, settings: Settings) -> None:
    if not settings.telegram_admin_ids:
        return
    btn = _menu_button(settings.miniapp_public_url if settings.miniapp_enabled else None)
    for admin_id in settings.telegram_admin_ids:
        try:
            await bot.set_chat_menu_button(chat_id=admin_id, menu_button=btn)
        except AiogramError as exc:
            logger.warning(
                "Mini App menu button for chat %s failed (%s)", admin_id, type(exc).__name__
            )


async def ensure_webhook_clean(bot: Bot) -> tuple[str, str]:
    """Delete a configured webhook and re-check that polling can own updates."""
    before = (await bot.get_webhook_info()).url or ""
    if before:
        await bot.delete_webhook(drop_pending_updates=False)
    if after := (await bot.get_webhook_info()).url or "":
        raise RuntimeError("Telegram webhook remains configured after deletion")
    return before, after


@dataclass(slots=True)
class TelegramRuntime:
    """Lifecycle wrapper usable by App/CLI integration."""

    settings: Settings
    bot: Bot
    dispatcher: Dispatcher
    tracker: BoundedTaskTracker
    _transport_closed: bool = False
    _session_closed: bool = False
    _shutdown_lock: asyncio.Lock = field(default_factory=asyncio.Lock, init=False, repr=False)

    @classmethod
    def build(cls, settings: Settings, application: ApplicationProtocol) -> TelegramRuntime:
        if application is None:
            raise ValueError("Telegram runtime requires an application protocol")
        tracker = BoundedTaskTracker(settings.telegram_tasks_concurrency_limit)
        return cls(
            settings,
            create_bot(settings),
            create_dispatcher(settings, application, task_tracker=tracker),
            tracker,
        )

    async def startup(self) -> None:
        await ensure_webhook_clean(self.bot)
        url = self.settings.miniapp_public_url or None if self.settings.miniapp_enabled else None
        for step, label in (
            (lambda: register_commands(self.bot, web_app_url=url), "command registration"),
            (lambda: install_admin_webapp_buttons(self.bot, self.settings), "admin menu buttons"),
        ):
            try:
                await step()
            except AiogramError as exc:
                logger.warning("Telegram %s failed (%s)", label, type(exc).__name__)

    async def run(
        self, stop_event: asyncio.Event | None = None, *, close_session: bool = True
    ) -> None:
        polling: asyncio.Task[None] | None = None
        stop_wait: asyncio.Task[bool] | None = None
        try:
            await self.startup()
            polling = asyncio.create_task(
                self.dispatcher.start_polling(
                    self.bot,
                    polling_timeout=self.settings.telegram_polling_timeout_s,
                    handle_as_tasks=True,
                    allowed_updates=self.dispatcher.resolve_used_update_types(),
                    handle_signals=True,
                    close_bot_session=False,
                    tasks_concurrency_limit=self.settings.telegram_tasks_concurrency_limit,
                )
            )
            if stop_event is None:
                await polling
            else:
                stop_wait = asyncio.create_task(stop_event.wait())
                done, _ = await asyncio.wait(
                    (polling, stop_wait), return_when=asyncio.FIRST_COMPLETED
                )
                if polling in done:
                    stop_event.set()
                    await polling
                else:
                    try:
                        await self.dispatcher.stop_polling()
                    except RuntimeError:
                        polling.cancel()
                        await asyncio.gather(polling, return_exceptions=True)
                    else:
                        await polling
        finally:
            for task in (stop_wait, polling):
                if task is not None:
                    if not task.done():
                        task.cancel()
                    await asyncio.gather(task, return_exceptions=True)
            await self.shutdown(close_session=close_session)

    async def shutdown(self, *, close_session: bool = True) -> None:
        async with self._shutdown_lock:
            if not self._transport_closed:
                self._transport_closed = True
                self.tracker.close_admission()
                await self.tracker.drain(timeout=10.0)
            if close_session and not self._session_closed:
                self._session_closed = True
                await self.bot.session.close()

    async def close_session(self) -> None:
        async with self._shutdown_lock:
            if not self._session_closed:
                self._session_closed = True
                await self.bot.session.close()


async def run_polling(
    settings: Settings, application: ApplicationProtocol, *, stop_event: asyncio.Event | None = None
) -> None:
    await TelegramRuntime.build(settings, application).run(stop_event=stop_event)
