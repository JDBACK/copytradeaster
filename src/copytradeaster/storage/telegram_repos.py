"""Backward-compatible facade re-exporting Telegram user, request, and outbox repos."""

from __future__ import annotations

from copytradeaster.storage import outbox_repo as _out
from copytradeaster.storage import telegram_users_repo as _tg

AccessRequestQueueFullError = _tg.AccessRequestQueueFullError
NotificationOutboxRepo = _out.NotificationOutboxRepo
TelegramAccessRequestRepo, TelegramUserRepo = _tg.TelegramAccessRequestRepo, _tg.TelegramUserRepo
