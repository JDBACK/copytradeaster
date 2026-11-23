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
    """Server-derived access result for the Mini App session gate."""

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
    """Overall P2.5 System Status verdict (Mini App + Telegram authority).

    Precedence is fixed: ``blocked`` → ``degraded`` → ``stale`` → ``ready``.
    ``ready`` is only allowed when every backend-authoritative evidence —
    usable account, READY system, non-blocked copy, fresh Aster snapshot,
    valid signed permissions — holds at once.
    """

    READY = "ready"
    STALE = "stale"
    DEGRADED = "degraded"
    BLOCKED = "blocked"


class AsterState(StrEnum):
    """Exchange-link state derived from account binding + snapshot freshness.

    No separate Aster ping exists: ``ok`` requires a provably fresh snapshot,
    ``stale`` keeps the last cached snapshot after a refresh failure or TTL
    expiry, ``blocked`` means the account/runtime binding is gone, and
    ``unknown`` means no provable data exists (never shown as healthy).
    """

    OK = "ok"
    STALE = "stale"
    BLOCKED = "blocked"
    UNKNOWN = "unknown"


class PermissionsState(StrEnum):
    """Agent-permission state from signed validation evidence.

    A cached permission row is never fresh evidence on its own: only a
    signed refresh (or a TTL-bounded recent check) counts as ``valid``.
    A proven rejection is ``blocked``; anything else without proof is
    ``stale``/``unavailable`` with a ``refresh`` remediation.
    """

    VALID = "valid"
    STALE = "stale"
    BLOCKED = "blocked"
    UNAVAILABLE = "unavailable"


class StatusReason(StrEnum):
    """Closed typed reason behind a non-ready status (never free-form text)."""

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
    """Executable remediation set for P2.5 (intentionally tiny).

    ``refresh`` means only a repeated ``status(refresh=True)``; ``open_bot``
    means only the existing ``closeMiniApp()`` return to the Telegram chat.
    The field is ``None`` when no action is required (fresh ``ready``).
    """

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
    """Dashboard aggregate over one consistent snapshot.

    No summed ``risk_to_stop`` total: the per-position estimate is not a
    guaranteed loss bound (plan §5), so the aggregate carries counts and
    the proven unrealized total only.
    """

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
    # P2.6 shared Builder verdict: True only for a current authoritative
    # ``verified`` attestation from the same truth as AccountBuilderDTO.
    builder_verified: bool = False
    # S1.4 account aggregate over one consistent snapshot; None when the
    # snapshot is missing. Additive: old consumers ignore it.
    overview: AccountOverview | None = None


@dataclass(frozen=True, slots=True)
class StatusDTO:
    """Public P2.5 System Status contract (Mini App + Telegram authority).

    Every field is a backend-authoritative fact: the frontend formats time
    but never decides health from age.  The DTO carries no raw message,
    no ``aster_connected`` boolean, no ambiguous ``last_refresh_at`` — only
    typed states, a closed reason, one executable remediation, masked
    identities, and evidence timestamps.  ``last_check_at`` is the oldest
    mandatory evidence (conservative), never the time of a failed attempt.
    """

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
    # P2.6 shared Builder verdict, same truth as DashboardDTO/AccountBuilderDTO.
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
    """Public Mini App risk contract (P2.4 — Risk on Stop)."""

    risk_percent: Decimal
    min: Decimal = RISK_MIN
    max: Decimal = RISK_MAX
    step: Decimal = RISK_STEP
    presets: tuple[Decimal, ...] = RISK_PRESETS
    risk_base: str = RISK_BASE


@dataclass(frozen=True, slots=True)
class RiskPreviewStep:
    """Server-computed money example for one allowed risk percent."""

    risk_percent: Decimal
    budget_usdt: Decimal


@dataclass(frozen=True, slots=True)
class RiskPreviewDTO:
    """Money examples for every allowed risk step over one snapshot."""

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
    """Proven resume facts so the confirmation explains the real outcome."""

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


__all__ = [
    "AccessRequestStatus",
    "AccountOverview",
    "AsterState",
    "Confirmation",
    "ConfirmationAction",
    "CopyState",
    "DashboardDTO",
    "MiniAppAccessState",
    "MiniAppConnectionState",
    "NotificationSettingsDTO",
    "PermissionSummary",
    "PermissionsState",
    "RISK_BASE",
    "RISK_MAX",
    "RISK_MIN",
    "RISK_PRESETS",
    "RISK_STEP",
    "ResumeContextDTO",
    "RiskCoverage",
    "RiskDTO",
    "RiskPreviewDTO",
    "RiskPreviewStep",
    "RiskUpdateInput",
    "SnapshotFreshness",
    "StatusDTO",
    "StatusReason",
    "StatusRemediation",
    "StatusState",
    "SystemState",
    "UserContext",
    "UserRole",
]
