"""Telegram router composition kept separate from runtime lifecycle."""

from copytradeaster.telegram.routers.access import create_access_router
from copytradeaster.telegram.routers.admin import create_admin_router
from copytradeaster.telegram.routers.common import create_common_router
from copytradeaster.telegram.routers.settings import create_settings_router

__all__ = [
    "create_access_router",
    "create_admin_router",
    "create_common_router",
    "create_settings_router",
]
