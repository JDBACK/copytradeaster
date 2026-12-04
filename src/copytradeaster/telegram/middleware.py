"""Transport middleware for the Stage 2 Telegram boundary."""

from __future__ import annotations

import asyncio
import contextlib
import re
from collections.abc import Awaitable, Callable
from typing import Any

from aiogram import BaseMiddleware
from aiogram.exceptions import AiogramError
from aiogram.types import CallbackQuery, InaccessibleMessage, Message, Update

from copytradeaster.application.models import ApplicationProtocol, UserContext
from copytradeaster.telegram.access import GuestAccessCallback

Handler = Callable[[Any, dict[str, Any]], Awaitable[Any]]
_START_CMD_RE = re.compile(r"^/start(?:@[A-Za-z0-9_]+)?(?:\s|$)")


class BoundedTaskTracker:
    """Bounded admission and drain gate for update tasks."""

    def __init__(self, limit: int = 16) -> None:
        if limit <= 0:
            raise ValueError("task tracker limit must be positive")
        self.limit, self._accepting = limit, True
        self._tasks: set[asyncio.Task[Any]] = set()
        self._guard = asyncio.Lock()

    @property
    def active_count(self) -> int:
        return len(self._tasks)

    @property
    def accepting(self) -> bool:
        return self._accepting

    async def admit(self) -> bool:
        if (task := asyncio.current_task()) is None:
            return False
        async with self._guard:
            if not self._accepting or len(self._tasks) >= self.limit:
                return False
            self._tasks.add(task)
            return True

    async def release(self) -> None:
        if (task := asyncio.current_task()) is not None:
            async with self._guard:
                self._tasks.discard(task)

    async def run(self, handler: Handler, event: Any, data: dict[str, Any]) -> Any:
        if not await self.admit():
            await _busy_response(event)
            return None
        try:
            return await handler(event, data)
        finally:
            await self.release()

    def close_admission(self) -> None:
        self._accepting = False

    async def drain(self, timeout: float = 10.0) -> None:
        async with self._guard:
            pending = tuple(t for t in self._tasks if not t.done())
        if not pending:
            return
        _, still = await asyncio.wait(pending, timeout=max(timeout, 0.001))
        for task in still:
            task.cancel()
        if still:
            await asyncio.gather(*still, return_exceptions=True)


class TelegramTaskMiddleware(BaseMiddleware):
    def __init__(self, tracker: BoundedTaskTracker) -> None:
        self.tracker = tracker

    async def __call__(self, handler: Handler, event: Any, data: dict[str, Any]) -> Any:
        return await self.tracker.run(handler, event, data)


class CallbackAnswerMiddleware(BaseMiddleware):
    """Acknowledge callbacks before aiogram's FSM SimpleEventIsolation can block the spinner."""

    async def __call__(self, handler: Handler, event: Any, data: dict[str, Any]) -> Any:
        query = event.callback_query if isinstance(event, Update) else event
        if isinstance(query, CallbackQuery):
            msg = query.message
            text = (
                "Меню недоступно, откройте /menu"
                if isinstance(msg, InaccessibleMessage)
                else "Недоступно"
                if msg is None or (isinstance(msg, Message) and msg.chat.type != "private")
                else None
            )
            with contextlib.suppress(AiogramError):
                await query.answer(text=text, cache_time=0)
        return await handler(event, data)


class PrivateChatAuthorizationMiddleware(BaseMiddleware):
    """Reject group/channel updates before any application handler runs."""

    def __init__(self, application: ApplicationProtocol | None = None) -> None:
        self.application = application

    async def __call__(self, handler: Handler, event: Any, data: dict[str, Any]) -> Any:
        uid, cid, chat_type = _event_identity(event)
        if uid is None or chat_type != "private":
            return None
        try:
            ctx = (
                await self.application.authorize(uid, cid, chat_type)
                if self.application is not None
                else UserContext(user_id=uid, chat_id=cid, allowed=True)
            )
        except Exception:
            ctx = None
        if ctx is None or (not ctx.allowed and not _guest_access_event(event)):
            await _reply_private(event, "Доступ пока не открыт. Начните с /start.")
            return None
        data["user_context"] = ctx
        return await handler(event, data)


def _event_identity(event: Any) -> tuple[int | None, int, str]:
    if isinstance(event, Message):
        return (event.from_user.id if event.from_user else None), event.chat.id, event.chat.type
    if isinstance(event, CallbackQuery):
        uid, msg = (event.from_user.id if event.from_user else None), event.message
        if isinstance(msg, Message):
            return uid, msg.chat.id, msg.chat.type
        inaccessible = isinstance(msg, InaccessibleMessage)
        return (
            uid,
            (msg.chat.id if inaccessible else 0),
            ("inaccessible" if inaccessible else "inline"),
        )
    return None, 0, "unknown"


def _guest_access_event(event: Any) -> bool:
    if isinstance(event, Message):
        return _START_CMD_RE.match(event.text or "") is not None
    if isinstance(event, CallbackQuery) and isinstance(event.message, Message):
        if event.message.chat.type != "private" or not isinstance(event.data, str):
            return False
        with contextlib.suppress(TypeError, ValueError):
            GuestAccessCallback.unpack(event.data)
            return True
    return False


async def _reply_private(event: Any, text: str) -> None:
    if isinstance(event, Message) and event.chat.type == "private":
        with contextlib.suppress(AiogramError):
            await event.answer(text)


async def _busy_response(event: Any) -> None:
    await _reply_private(event, "Сервис занят, повторите чуть позже.")
