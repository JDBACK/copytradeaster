"""Structured notifications and SQLite-backed Telegram delivery."""

from .console import ConsoleNotifier, notify
from .formatter import format_confirmed_action, format_skip_reason
from .models import (
    MAX_NOTIFICATION_TEXT,
    NOTIFICATION_ACTIONS,
    NotificationEvent,
    NotificationSeverity,
    clip_plain_text,
)
from .protocol import CallableNotifier, Notifier, as_notifier
from .router import NotificationRouter
from .trade_cards import event_notification_action, format_user_event, rewrite_closed_card_with_net
from .worker import TelegramOutboxWorker

__all__ = (
    ("CallableNotifier", "ConsoleNotifier", "MAX_NOTIFICATION_TEXT", "NOTIFICATION_ACTIONS")
    + ("NotificationEvent", "NotificationRouter", "NotificationSeverity", "Notifier")
    + ("TelegramOutboxWorker", "as_notifier", "clip_plain_text", "event_notification_action")
    + ("format_confirmed_action", "format_skip_reason", "format_user_event", "notify")
    + ("rewrite_closed_card_with_net",)
)
