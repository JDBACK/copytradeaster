"""Bounded Telegram outbox worker with leases and safe retry policy."""

from __future__ import annotations

import asyncio
import contextlib
import random
import time
import uuid
from collections.abc import Awaitable, Callable
from datetime import UTC, datetime, timedelta
from typing import Any
from urllib.parse import quote, urlsplit, urlunsplit

import httpx
from aiogram import exceptions as tg_exc
from aiogram import types as tg_types

from copytradeaster.logging_utils import get_logger
from copytradeaster.storage.repositories import NotificationOutboxRepo, TelegramUserRepo

from .models import NOTIFICATION_ACTIONS, clip_plain_text
from .router import NotificationRouter

log = get_logger(__name__)
BotSender = Callable[[int, str], Awaitable[Any]]
UserEventRenderer = Callable[[Any, str], Awaitable[str | None]]

OPEN_TRADE_BUTTON_TEXT = "Открыть сделку"
REENTRY_CONFIRM_BUTTON_TEXT = "🔄 Перезайти обратно"
REENTRY_SKIP_BUTTON_TEXT = "⏭ Пропустить"
REENTRY_CALLBACK_MAX_BYTES = 64
_TRANSPORT_ERRORS = (
    tg_exc.TelegramNetworkError,
    tg_exc.TelegramServerError,
    httpx.HTTPError,
    TimeoutError,
    OSError,
)


def reentry_keyboard(token: Any | None) -> tg_types.InlineKeyboardMarkup | None:
    """Two-button inline keyboard for an operator Re-Entry Prompt (<= 64-byte callback_data)."""
    raw = str(token or "").strip()
    if not raw or not raw.isascii() or ":" in raw or any(ch.isspace() for ch in raw):
        return None
    confirm_data, skip_data = f"reentry:confirm:{raw}", f"reentry:skip:{raw}"
    if (
        len(confirm_data.encode("utf-8")) > REENTRY_CALLBACK_MAX_BYTES
        or len(skip_data.encode("utf-8")) > REENTRY_CALLBACK_MAX_BYTES
    ):
        return None
    return tg_types.InlineKeyboardMarkup(
        inline_keyboard=[
            [
                tg_types.InlineKeyboardButton(
                    text=REENTRY_CONFIRM_BUTTON_TEXT, callback_data=confirm_data
                ),
                tg_types.InlineKeyboardButton(
                    text=REENTRY_SKIP_BUTTON_TEXT, callback_data=skip_data
                ),
            ]
        ]
    )


def trade_keyboard(
    trade_ref: Any | None, action: Any | None, base_url: str | None
) -> tg_types.InlineKeyboardMarkup | None:
    """Episode deep-link button for a structured outbox row."""
    ref, base = str(trade_ref or ""), (base_url or "").rstrip("/")
    if action != "open_trade" or action not in NOTIFICATION_ACTIONS or not ref or not base:
        return None
    p = urlsplit(base)
    if p.scheme != "https" or not p.netloc:
        return None
    path = p.path.rstrip("/")
    path = path if path.endswith("/miniapp") else f"{path}/miniapp"
    url = urlunsplit((p.scheme, p.netloc, f"{path}/", f"trade={quote(ref, safe='')}", ""))
    btn = tg_types.InlineKeyboardButton(
        text=OPEN_TRADE_BUTTON_TEXT, web_app=tg_types.WebAppInfo(url=url)
    )
    return tg_types.InlineKeyboardMarkup(inline_keyboard=[[btn]])


class TelegramOutboxWorker:
    """Deliver pending outbox rows without coupling trading completion to Telegram."""

    def __init__(
        self,
        bot: Any | None = None,
        db: Any | None = None,
        *,
        sender: BotSender | None = None,
        outbox: NotificationOutboxRepo | None = None,
        users: TelegramUserRepo | None = None,
        worker_id: str | None = None,
        concurrency: int = 2,
        poll_interval: float = 0.25,
        lease_seconds: int = 30,
        max_attempts: int = 5,
        per_chat_interval: float = 1.0,
        retry_base: float = 1.0,
        retry_max: float = 60.0,
        retry_jitter: float = 0.25,
        drain_timeout: float = 5.0,
        webapp_base_url: str | None = None,
        trade_links_enabled: bool = False,
        user_events_only: bool = False,
        maintenance_interval: float = 3600.0,
        lease_recovery_interval: float = 5.0,
        user_event_renderer: UserEventRenderer | None = None,
    ) -> None:
        if bot is None and sender is None:
            raise ValueError("bot or sender is required")
        if not 1 <= concurrency <= 4:
            raise ValueError("concurrency must be between 1 and 4")
        pos = (
            poll_interval,
            lease_seconds,
            max_attempts,
            drain_timeout,
            maintenance_interval,
            lease_recovery_interval,
        )
        if min(pos) <= 0 or min(per_chat_interval, retry_base, retry_max, retry_jitter) < 0:
            raise ValueError("intervals must be positive and delays non-negative")
        if (outbox is None or users is None) and db is None:
            raise ValueError("db is required when repositories are not supplied")
        self._bot, self._sender = bot, sender
        self._outbox = outbox or NotificationOutboxRepo(db)
        self._users = users or TelegramUserRepo(db)
        self._webapp_url = (webapp_base_url or "").rstrip("/") or None
        self._flags = (user_events_only, bool(trade_links_enabled))
        self._worker_id, self._renderer = (
            worker_id or f"telegram-{uuid.uuid4().hex}",
            user_event_renderer,
        )
        self._concurrency, self._poll_s = concurrency, poll_interval
        self._lease_s, self._max_attempts = lease_seconds, max_attempts
        self._pace_s, self._drain_s = per_chat_interval, drain_timeout
        self._retry_cfg = (retry_base, retry_max, retry_jitter)
        self._bg_iv = (maintenance_interval, lease_recovery_interval)
        self._stop_ev, self._lock = asyncio.Event(), asyncio.Lock()
        self._tasks: list[asyncio.Task[None]] = []
        self._chat_locks: dict[int, asyncio.Lock] = {}
        self._last_send: dict[int, float] = {}
        self._delivery_n, self._started = 0, False

    async def start(self) -> None:
        async with self._lock:
            if self._started:
                return
            await self._outbox.recover_expired()
            await self._prune_retention()
            self._stop_ev.clear()
            w, (maint_iv, lease_iv) = self._worker_id, self._bg_iv
            delivery = [
                asyncio.create_task(self._worker_loop(i), name=f"{w}-{i}")
                for i in range(self._concurrency)
            ]
            bg = [
                asyncio.create_task(self._periodic_loop(iv, cb, lbl), name=f"{w}-{sfx}")
                for iv, cb, lbl, sfx in (
                    (maint_iv, self._prune_retention, "maintenance", "maint"),
                    (lease_iv, self._outbox.recover_expired, "lease recovery", "lease-recovery"),
                )
            ]
            self._delivery_n, self._tasks, self._started = len(delivery), [*delivery, *bg], True

    async def _periodic_loop(
        self, interval: float, cb: Callable[[], Awaitable[Any]], label: str
    ) -> None:
        while not self._stop_ev.is_set():
            try:
                await asyncio.wait_for(self._stop_ev.wait(), timeout=interval)
            except TimeoutError:
                try:
                    await cb()
                except Exception:
                    log.exception("outbox %s tick failed", label)
            except asyncio.CancelledError:
                raise
            except Exception:
                log.exception("outbox %s loop failed", label)

    async def _prune_retention(self) -> None:
        try:
            now = datetime.now(UTC)
            await self._outbox.prune_terminal(before=now - timedelta(days=7), statuses=("SENT",))
            await self._outbox.prune_terminal(before=now - timedelta(days=30), statuses=("FAILED",))
        except Exception:
            log.exception("terminal outbox prune failed")

    async def run(self) -> None:
        await self.start()
        try:
            await self._stop_ev.wait()
        finally:
            await self.stop()

    async def stop(self, *, drain: bool = False, timeout: float | None = None) -> None:
        async with self._lock:
            if not self._started:
                if drain:
                    await self.drain(timeout=timeout)
                return
            t0, wait_s = time.monotonic(), self._drain_s if timeout is None else timeout
            self._stop_ev.set()
            tasks = tuple(self._tasks)
            try:
                if tasks:
                    try:
                        await asyncio.wait_for(
                            asyncio.gather(*tasks, return_exceptions=True), timeout=wait_s
                        )
                    except TimeoutError:
                        for t in tasks:
                            t.cancel()
                        await asyncio.gather(*tasks, return_exceptions=True)
                if drain and (rem := wait_s - (time.monotonic() - t0)) > 0:
                    await self.drain(timeout=rem)
            finally:
                self._tasks, self._started = [], False

    async def drain(self, *, timeout: float | None = None) -> int:
        """Process pending rows until empty or the bounded deadline expires."""
        deadline = time.monotonic() + (self._drain_s if timeout is None else timeout)
        done = 0
        while (rem := deadline - time.monotonic()) > 0:
            try:
                if not await asyncio.wait_for(self.process_once(), timeout=rem):
                    break
            except TimeoutError:
                break
            done += 1
        return done

    async def process_once(self) -> bool:
        """Recover stale leases, claim one row, and attempt one delivery."""
        await self._outbox.recover_expired()
        if (
            row := await self._outbox.claim_one(self._worker_id, lease_seconds=self._lease_s)
        ) is None:
            return False
        await self._deliver(row)
        return True

    async def status(self) -> dict[str, int]:
        counts = await self._outbox.counts()
        counts.update(
            WORKER_TASKS=self._delivery_n if self._started else 0, STARTED=int(self._started)
        )
        return counts

    async def _worker_loop(self, index: int) -> None:
        wid = f"{self._worker_id}:{index}"
        while not self._stop_ev.is_set():
            try:
                if (
                    row := await self._outbox.claim_one(wid, lease_seconds=self._lease_s)
                ) is not None:
                    await self._deliver(row, worker_id=wid)
                    continue
            except asyncio.CancelledError:
                raise
            except Exception:
                log.exception("notification worker iteration failed")
            with contextlib.suppress(TimeoutError):
                await asyncio.wait_for(self._stop_ev.wait(), timeout=self._poll_s)

    async def _retry(
        self, row: dict[str, Any], wid: str, code: str, delay_s: float | None = None
    ) -> None:
        if delay_s is None:
            base, cap, jitter = self._retry_cfg
            delay_s = min(cap, base * (2 ** max(0, max(1, int(row["attempts"])) - 1)))
            delay_s += random.uniform(0, jitter) if jitter else 0.0
        when = datetime.now(UTC) + timedelta(seconds=delay_s)
        await self._outbox.retry(
            row["id"], code, available_at=when, max_attempts=self._max_attempts, worker_id=wid
        )

    async def _deliver(self, raw_row: Any, *, worker_id: str | None = None) -> None:
        wid, row = worker_id or self._worker_id, dict(raw_row)
        user_events_only, links_on = self._flags
        if user_events_only and row["kind"] == "execution.confirmed":
            await self._outbox.fail(row["id"], "superseded_by_user_events", wid)
            return
        uid, cid = int(row["telegram_user_id"]), int(row["chat_id"])
        if not any(
            NotificationRouter._deliverable(r)
            for r in await self._users.notification_recipients(telegram_user_ids=[uid])
        ):
            await self._outbox.fail(row["id"], "recipient_disabled", wid)
            return
        action, trade_ref = row.get("action"), row.get("trade_ref")
        if action == "reentry_prompt" and cid > 0:
            markup = reentry_keyboard(trade_ref)
        elif links_on and cid == uid:
            markup = trade_keyboard(trade_ref, action, self._webapp_url)
        else:
            markup = None
        text = str(row["text"])
        if (
            self._renderer
            and str(row.get("event_key") or "").startswith("user-event:")
            and row.get("account_id")
        ):
            try:
                if (fresh := await self._renderer(raw_row, text)) is not None:
                    text = fresh
            except Exception:
                log.warning("user-event re-render failed account_id=%s", row["account_id"])
        async with self._chat_locks.setdefault(cid, asyncio.Lock()):
            if (
                self._pace_s > 0
                and (prev := self._last_send.get(cid)) is not None
                and (delay := self._pace_s - (time.monotonic() - prev)) > 0
            ):
                await asyncio.sleep(delay)
            try:
                delivered = clip_plain_text(text)
                if self._sender is not None:
                    await self._sender(cid, delivered)
                else:
                    kw: dict[str, Any] = {"chat_id": cid, "text": delivered, "parse_mode": None}
                    if markup is not None:
                        kw["reply_markup"] = markup
                    await self._bot.send_message(**kw)
                if delivered != str(row["text"]):
                    with contextlib.suppress(Exception):
                        await self._outbox.update_text(row["id"], delivered)
            except tg_exc.TelegramRetryAfter as exc:
                await self._retry(row, wid, "telegram_retry_after", max(1, int(exc.retry_after)))
            except tg_exc.TelegramForbiddenError:
                await self._outbox.fail(row["id"], "telegram_forbidden", wid)
                try:
                    await self._users.disable_notifications(uid)
                except Exception:
                    log.exception("failed to disable forbidden notification recipient")
            except tg_exc.TelegramBadRequest:
                await self._outbox.fail(row["id"], "telegram_bad_request", wid)
            except _TRANSPORT_ERRORS:
                await self._retry(row, wid, "transport_error")
            except Exception:
                await self._retry(row, wid, "send_error")
            else:
                await self._outbox.mark_sent(row["id"], wid)
            finally:
                self._last_send[cid] = time.monotonic()
