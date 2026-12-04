"""Status, dashboard, risk, notification, and confirmation DTOs and enums."""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime
from decimal import Decimal
from enum import StrEnum


class UserRole(StrEnum):
    USER = "USER"
    ADMIN = "ADMIN"


class AccessRequestStatus(StrEnum):
    PENDING = "PENDING"
    APPROVED = "APPROVED"
    REJECTED = "REJECTED"


class CopyState(StrEnum):
    EMPTY = "empty"
    ACTIVE = "active"
    PAUSED = "paused"
    DEGRADED = "degraded"
    BLOCKED = "blocked"


class MiniAppAccessState(StrEnum):
    APPROVED = "approved"
    PENDING = "pending"
    REJECTED = "rejected"
    UNKNOWN = "unknown"


class SystemState(StrEnum):
    READY = "ready"
    STALE = "stale"
    DEGRADED = "degraded"
    UNKNOWN = "unknown"


class StatusState(StrEnum):
    READY = "ready"
    STALE = "stale"
    DEGRADED = "degraded"
    BLOCKED = "blocked"


class AsterState(StrEnum):
    OK = "ok"
    STALE = "stale"
    BLOCKED = "blocked"
    UNKNOWN = "unknown"


class PermissionsState(StrEnum):
    VALID = "valid"
    STALE = "stale"
    BLOCKED = "blocked"
    UNAVAILABLE = "unavailable"


class StatusReason(StrEnum):
    NONE = "none"
    ACCOUNT_NOT_CONNECTED = "account_not_connected"
    ACCOUNT_DISCONNECTED = "account_disconnected"
    SYSTEM_NOT_READY = "system_not_ready"
    SYSTEM_STALE = "system_stale"
    SYSTEM_DEGRADED = "system_degraded"
    ASTER_UNAVAILABLE = "aster_unavailable"
    SNAPSHOT_MISSING = "snapshot_missing"
    SNAPSHOT_STALE = "snapshot_stale"
    PERMISSION_UNAVAILABLE = "permission_unavailable"
    PERMISSION_STALE = "permission_stale"
    PERMISSION_INVALID = "permission_invalid"
    COPY_BLOCKED = "copy_blocked"
    COPY_DEGRADED = "copy_degraded"


class StatusRemediation(StrEnum):
    REFRESH = "refresh"
    OPEN_BOT = "open_bot"


class ConfirmationAction(StrEnum):
    RESUME = "resume"
    EMERGENCY = "emergency"
    DISCONNECT = "disconnect"
    GLOBAL_RESUME = "global_resume"
    GLOBAL_PAUSE = "global_pause"
    GLOBAL_EMERGENCY = "global_emergency"


class MiniAppConnectionState(StrEnum):
    EMPTY = "empty"
    ONBOARDING = "onboarding"
    RECOVERY_REQUIRED = "recovery_required"
    CONNECTED = "connected"


class SnapshotFreshness(StrEnum):
    FRESH = "fresh"
    STALE = "stale"
    UNAVAILABLE = "unavailable"


class RiskCoverage(StrEnum):
    COMPLETE = "complete"
    PARTIAL = "partial"
    UNAVAILABLE = "unavailable"


@dataclass(frozen=True, slots=True)
class UserContext:
    user_id: int
    chat_id: int
    role: UserRole = UserRole.USER
    account_id: str | None = None
    allowed: bool = False

    @property
    def is_admin(self) -> bool:
        return self.role is UserRole.ADMIN


@dataclass(frozen=True, slots=True)
class PermissionSummary:
    can_read: bool | None = None
    can_perp_trade: bool | None = None
    can_withdraw: bool | None = None
    whitelist_ok: bool | None = None
    checked_at: datetime | None = None
    warning: str | None = None


@dataclass(frozen=True, slots=True)
class AccountOverview:
    as_of: datetime | None
    freshness: SnapshotFreshness
    open_count: int | None
    unrealized_pnl_usdt: str | None
    available_usdt: str | None
    protected_count: int | None
    risk_coverage: RiskCoverage


@dataclass(frozen=True, slots=True)
class DashboardDTO:
    copy_state: CopyState = CopyState.EMPTY
    system_state: SystemState = SystemState.UNKNOWN
    account_id: str | None = None
    account_masked: str | None = None
    signer_masked: str | None = None
    risk_percent: Decimal | None = None
    max_leverage: int | None = None
    open_positions: int | None = None
    updated_at: datetime | None = None
    snapshot_captured_at: datetime | None = None
    message: str | None = None
    permission: PermissionSummary = field(default_factory=PermissionSummary)
    notification_enabled: bool = True
    is_admin: bool = False
    builder_verified: bool = False
    overview: AccountOverview | None = None


@dataclass(frozen=True, slots=True)
class StatusDTO:
    state: StatusState = StatusState.BLOCKED
    system_state: SystemState = SystemState.UNKNOWN
    copy_state: CopyState = CopyState.EMPTY
    aster_state: AsterState = AsterState.UNKNOWN
    permissions_state: PermissionsState = PermissionsState.UNAVAILABLE
    account_masked: str | None = None
    signer_masked: str | None = None
    positions_count: int | None = None
    permissions: PermissionSummary = field(default_factory=PermissionSummary)
    snapshot_captured_at: datetime | None = None
    last_check_at: datetime | None = None
    age_seconds: int | None = None
    reason: StatusReason = StatusReason.SYSTEM_NOT_READY
    remediation: StatusRemediation | None = None
    builder_verified: bool = False


RISK_MIN = Decimal("0.005")
RISK_MAX = Decimal("0.05")
RISK_STEP = Decimal("0.005")
RISK_PRESETS: tuple[Decimal, ...] = (
    Decimal("0.01"),
    Decimal("0.02"),
    Decimal("0.03"),
    Decimal("0.05"),
)
RISK_BASE = "available_balance"


@dataclass(frozen=True, slots=True)
class RiskDTO:
    risk_percent: Decimal
    min: Decimal = RISK_MIN
    max: Decimal = RISK_MAX
    step: Decimal = RISK_STEP
    presets: tuple[Decimal, ...] = RISK_PRESETS
    risk_base: str = RISK_BASE


@dataclass(frozen=True, slots=True)
class RiskPreviewStep:
    risk_percent: Decimal
    budget_usdt: Decimal


@dataclass(frozen=True, slots=True)
class RiskPreviewDTO:
    available_usdt: Decimal | None
    steps: tuple[RiskPreviewStep, ...]
    snapshot_captured_at: datetime | None
    freshness: SnapshotFreshness


@dataclass(frozen=True, slots=True)
class RiskUpdateInput:
    risk_percent: Decimal | None = None
    max_leverage: int | None = None
    max_entry_deviation_pct: Decimal | None = None


@dataclass(frozen=True, slots=True)
class NotificationSettingsDTO:
    enabled: bool = True
    last_delivery_at: datetime | None = None
    pending: int = 0
    failed: int = 0


@dataclass(frozen=True, slots=True)
class ResumeContextDTO:
    master_in_position: bool | None
    snapshot_freshness: SnapshotFreshness
    permission_ok: bool | None


@dataclass(frozen=True, slots=True)
class Confirmation:
    token: str
    action: ConfirmationAction
    account_id: str | None
    expires_at: datetime | None = None
    resume_context: ResumeContextDTO | None = None
