"""Admin dashboard, user management, access request, and follower DTOs."""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime
from decimal import Decimal

from copytradeaster.application.dto.status import AccessRequestStatus, CopyState, SystemState


@dataclass(frozen=True, slots=True)
class AdminDashboardDTO:
    system_state: SystemState = SystemState.UNKNOWN
    global_pause: bool = False
    global_emergency: bool = False
    accounts_count: int = 0
    outbox_pending: int = 0
    outbox_failed: int = 0
    pending_access_requests: int = 0
    master_account_masked: str | None = None
    message: str | None = None


@dataclass(frozen=True, slots=True)
class AdminUserItem:
    user_id: int
    account_connected: bool = False
    notifications_enabled: bool = True
    access_enabled: bool = True
    is_admin: bool = False


@dataclass(frozen=True, slots=True)
class AdminUserPage:
    items: tuple[AdminUserItem, ...] = ()
    page: int = 0
    has_previous: bool = False
    has_next: bool = False


@dataclass(frozen=True, slots=True)
class AdminFollowerItem:
    account_id: str
    owner_user_id: int | None = None
    account_masked: str | None = None
    copy_state: CopyState = CopyState.DEGRADED
    risk_percent: Decimal | None = None


@dataclass(frozen=True, slots=True)
class AdminFollowerPage:
    items: tuple[AdminFollowerItem, ...] = ()
    page: int = 0
    has_previous: bool = False
    has_next: bool = False


@dataclass(frozen=True, slots=True)
class AccessRequestDTO:
    request_id: int
    user_id: int
    chat_id: int
    status: AccessRequestStatus
    username: str | None = None
    display_name: str | None = None
    requested_at: datetime | None = None
    decided_at: datetime | None = None
    decision_changed: bool = False
    # True only for the call that atomically inserted the PENDING row.
    created: bool = field(default=False, compare=False)


@dataclass(frozen=True, slots=True)
class AdminAccessRequestPage:
    items: tuple[AccessRequestDTO, ...] = ()
    page: int = 0
    has_previous: bool = False
    has_next: bool = False


__all__ = [
    "AccessRequestDTO",
    "AdminAccessRequestPage",
    "AdminDashboardDTO",
    "AdminFollowerItem",
    "AdminFollowerPage",
    "AdminUserItem",
    "AdminUserPage",
]
