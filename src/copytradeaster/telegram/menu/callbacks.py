"""Compact, typed Telegram callback definitions and 64-byte validation."""

from __future__ import annotations

import hashlib
from enum import StrEnum

from aiogram.filters.callback_data import CallbackData


class Screen(StrEnum):
    ACCESS = "access"
    HOME = "home"
    STATUS = "status"
    RISK = "risk"
    ACTIVITY = "activity"
    NOTIFICATIONS = "notifications"
    HELP = "help"
    SECURITY = "security"
    ACCOUNT = "account"
    ADMIN = "admin"
    ADMIN_USERS = "admin_users"
    ADMIN_FOLLOWERS = "admin_followers"
    ADMIN_REQUESTS = "admin_requests"
    CONFIRM = "confirm"
    ONBOARDING = "onboarding"
    ONBOARDING_ERROR = "onboarding_error"
    PROMPT = "prompt"


class MenuAction(StrEnum):
    HOME = "h"
    BACK = "b"
    CONNECT = "c"
    CONSENT = "co"
    STATUS = "s"
    STATUS_REFRESH = "sr"
    RISK = "r"
    RISK_EDIT = "ri"
    RISK_PRESET = "rx"
    ACTIVITY = "a"
    PAGE = "p"
    NOTIFICATIONS = "n"
    NOTIFICATIONS_TOGGLE = "nt"
    HELP = "he"
    HOW = "hw"
    SECURITY = "sec"
    ACCOUNT = "ac"
    REPLACE = "cp"
    PAUSE = "pa"
    RESUME = "rs"
    DISCONNECT = "dc"
    ADMIN = "ad"
    ADMIN_RECONCILE = "ar"
    ADMIN_PAUSE = "ap"
    ADMIN_RESUME = "av"
    ADMIN_EMERGENCY = "ae"
    ADMIN_USERS = "au"
    ADMIN_USER_ADD = "aa"
    ADMIN_USER_ALLOW = "al"
    ADMIN_USER_TOGGLE = "at"
    ADMIN_FOLLOWERS = "af"
    ADMIN_REQUESTS = "aq"
    ADMIN_FOLLOWER_RECONCILE = "fr"
    ONBOARDING_RETRY = "or"
    CONFIRM = "x"


class MenuCallback(CallbackData, prefix="m", sep=":"):
    action: MenuAction
    key: str = ""
    page: int = 0
    revision: int = 0
    token: str = ""


def callback_bytes(callback: MenuCallback) -> int:
    return len(callback.pack().encode("utf-8"))


def follower_selection_key(account_id: str) -> str:
    return hashlib.sha256(account_id.encode("utf-8")).hexdigest()[:16]


def _cb(action: MenuAction, revision: int, **kwargs: object) -> MenuCallback:
    if any(isinstance(v, str) and ":" in v for v in kwargs.values()):
        raise ValueError("callback fields must not contain the separator")
    cb = MenuCallback(action=action, revision=revision, **kwargs)
    # pack() validates Telegram's 64-byte UTF-8 callback_data cap at render time.
    cb.pack()
    return cb
