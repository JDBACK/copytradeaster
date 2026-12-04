"""Telegram router composition kept separate from runtime lifecycle."""

from copytradeaster.telegram.routers.access import create_access_router as create_access_router
from copytradeaster.telegram.routers.admin import create_admin_router as create_admin_router
from copytradeaster.telegram.routers.common import create_common_router as create_common_router
from copytradeaster.telegram.routers.reentry import (
    create_reentry_router as create_reentry_router,
)
from copytradeaster.telegram.routers.settings import (
    create_settings_router as create_settings_router,
)
