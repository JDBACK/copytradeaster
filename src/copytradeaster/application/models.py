"""Transport-neutral Stage 2 DTOs, errors, admin/onboarding models, and protocol."""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime
from decimal import Decimal
from enum import StrEnum

from copytradeaster.application.dto.history import (
    ActivityCategory,
    ActivityFeedPage,
    ActivityFilter,
    ActivityItem,
    ActivityPage,
    ActivityStatus,
    EpisodeMoneyView,
    EpisodeSource,
    FillFacts,
    HistoryQuality,
    MoneyComponent,
    MoneyState,
    PendingOperation,
    PositionPageDTO,
    PositionProtectionState,
    PositionSide,
    PositionSummaryDTO,
    TradeDetailDTO,
    TradeEventItem,
    TradeEventsPage,
    TradeListItem,
    TradeListPage,
    TradeState,
)
from copytradeaster.application.dto.protocol import ApplicationProtocol
from copytradeaster.application.dto.status import (
    RISK_BASE,
    RISK_MAX,
    RISK_MIN,
    RISK_PRESETS,
    RISK_STEP,
    AccessRequestStatus,
    AccountOverview,
    AsterState,
    Confirmation,
    ConfirmationAction,
    CopyState,
    DashboardDTO,
    MiniAppAccessState,
    MiniAppConnectionState,
    NotificationSettingsDTO,
    PermissionsState,
    PermissionSummary,
    ResumeContextDTO,
    RiskCoverage,
    RiskDTO,
    RiskPreviewDTO,
    RiskPreviewStep,
    RiskUpdateInput,
    SnapshotFreshness,
    StatusDTO,
    StatusReason,
    StatusRemediation,
    StatusState,
    SystemState,
    UserContext,
    UserRole,
)
from copytradeaster.onboarding.errors import OnboardingErrorCode


class ApplicationError(Exception):
    public_code = "application_error"


class AuthorizationError(ApplicationError):
    public_code = "not_authorized"


class ValidationError(ApplicationError):
    public_code = "invalid_input"


class OnboardingApplicationError(ApplicationError):
    public_code = "onboarding_error"

    def __init__(self, code: OnboardingErrorCode) -> None:
        if not isinstance(code, OnboardingErrorCode):
            raise TypeError("onboarding error code is invalid")
        self.code = code
        super().__init__(code.value)

    def __repr__(self) -> str:
        return f"OnboardingApplicationError(code={self.code.value!r})"


class NotReadyError(ApplicationError):
    public_code = "not_ready"


class StaleOperationError(ApplicationError):
    public_code = "stale_operation"


class ConfirmationExpiredError(ApplicationError):
    public_code = "confirmation_expired"


class TradeUnavailableError(ApplicationError):
    public_code = "trade_unavailable"


class HistoryPageChangedError(ApplicationError):
    public_code = "history_page_changed"


class TradeSplitError(ApplicationError):
    public_code = "trade_split"


class ServiceUnavailableError(ApplicationError):
    public_code = "service_unavailable"


class GlobalEmergencyActiveError(ServiceUnavailableError):
    public_code = "global_emergency_active"


class GlobalPauseActiveError(ServiceUnavailableError):
    public_code = "global_pause_active"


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
class AdminFollowerItem:
    account_id: str
    owner_user_id: int | None = None
    account_masked: str | None = None
    copy_state: CopyState = CopyState.DEGRADED
    risk_percent: Decimal | None = None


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
    created: bool = field(default=False, compare=False)


@dataclass(frozen=True, slots=True)
class _AdminPage[T]:
    items: tuple[T, ...] = ()
    page: int = 0
    has_previous: bool = False
    has_next: bool = False


@dataclass(frozen=True, slots=True)
class AdminUserPage(_AdminPage[AdminUserItem]):
    pass


@dataclass(frozen=True, slots=True)
class AdminFollowerPage(_AdminPage[AdminFollowerItem]):
    pass


@dataclass(frozen=True, slots=True)
class AdminAccessRequestPage(_AdminPage[AccessRequestDTO]):
    pass


@dataclass(frozen=True, slots=True)
class DirectCredentialsInput:
    user_address: str
    signer_address: str
    signer_private_key: str = field(repr=False)


@dataclass(frozen=True, slots=True)
class OnboardingResult:
    account_id: str
    account_masked: str
    signer_masked: str
    paused: bool = True
    message: str | None = None


@dataclass(frozen=True, slots=True)
class MiniAppSessionDTO:
    user_id: int
    access_state: MiniAppAccessState = MiniAppAccessState.UNKNOWN
    environment: str = "testnet"
    connection_state: MiniAppConnectionState = MiniAppConnectionState.EMPTY
    account_connected: bool = False
    account_masked: str | None = None
    copy_state: CopyState = CopyState.EMPTY
    is_admin: bool = False
    recovery_reason: str | None = None
    onboarding_state: str | None = None


@dataclass(frozen=True, slots=True)
class BuilderPrepareDTO:
    pending_id: str | None
    already_connected: bool = False
    user_masked: str | None = None
    agent_masked: str | None = None
    builder_masked: str | None = None
    builder_name: str = ""
    max_fee_rate: str = ""
    signature_plan: str = "combined_approve_agent"
    can_perp_trade: bool = True
    can_withdraw: bool = False
    agent_expires_at_ms: int = 0
    approval_expires_at_ms: int = 0
    eip712: dict = field(default_factory=dict)


@dataclass(frozen=True, slots=True)
class BuilderOnboardedDTO:
    account_id: str
    account_masked: str
    signer_masked: str
    builder_name: str
    max_fee_rate: str
    position_mode: str
    available_usdt: Decimal
    agent_expires_at_ms: int
    paused: bool = True
    message: str | None = None


class AccountBuilderState(StrEnum):
    VERIFIED = "verified"
    EXPIRING = "expiring"
    STALE = "stale"
    BLOCKED = "blocked"
    UNAVAILABLE = "unavailable"
    NOT_APPLICABLE = "not_applicable"


class AccountBuilderReason(StrEnum):
    NONE = "none"
    DIRECT_ACCOUNT = "direct_account"
    ACCOUNT_DISCONNECTED = "account_disconnected"
    AGENT_INVALID = "agent_invalid"
    AGENT_EXPIRING = "agent_expiring"
    BUILDER_NOT_CONFIRMED = "builder_not_confirmed"
    BUILDER_MISMATCH = "builder_mismatch"
    FEE_MISMATCH = "fee_mismatch"
    TRANSIENT_UNAVAILABLE = "transient_unavailable"
    SNAPSHOT_MISSING = "snapshot_missing"
    IDENTITY_CHANGED = "identity_changed"


class AccountBuilderRemediation(StrEnum):
    REFRESH = "refresh"
    REAUTHORIZE = "reauthorize"


@dataclass(frozen=True, slots=True)
class AccountBuilderDTO:
    identity_source: str = "direct"
    state: AccountBuilderState = AccountBuilderState.UNAVAILABLE
    reason: AccountBuilderReason = AccountBuilderReason.SNAPSHOT_MISSING
    remediation: AccountBuilderRemediation | None = AccountBuilderRemediation.REFRESH
    account_masked: str | None = None
    signer_masked: str | None = None
    builder_address_masked: str | None = None
    builder_name: str | None = None
    max_fee_rate: str | None = None
    permission: PermissionSummary = field(default_factory=PermissionSummary)
    agent_expires_at_ms: int | None = None
    verified_at: datetime | None = None
    last_check_at: datetime | None = None
    age_seconds: int | None = None


@dataclass(frozen=True, slots=True)
class BuilderReauthorizedDTO:
    account_id: str
    account_masked: str
    signer_masked: str
    builder_name: str
    max_fee_rate: str
    agent_expires_at_ms: int
    paused: bool = True
    message: str | None = None


__all__ = (
    ("AccessRequestDTO", "AdminAccessRequestPage", "AdminDashboardDTO", "AdminFollowerItem")
    + ("AdminFollowerPage", "AdminUserItem", "AdminUserPage", "ApplicationError")
    + ("AuthorizationError", "ConfirmationExpiredError", "GlobalEmergencyActiveError")
    + ("GlobalPauseActiveError", "HistoryPageChangedError", "NotReadyError")
    + ("OnboardingApplicationError", "ServiceUnavailableError", "StaleOperationError")
    + ("TradeSplitError", "TradeUnavailableError", "ValidationError", "ActivityCategory")
    + ("ActivityFeedPage", "ActivityFilter", "ActivityItem", "ActivityPage", "ActivityStatus")
    + ("EpisodeMoneyView", "EpisodeSource", "FillFacts", "HistoryQuality", "MoneyComponent")
    + ("MoneyState", "PendingOperation", "TradeDetailDTO", "TradeEventItem", "TradeEventsPage")
    + ("TradeListItem", "TradeListPage", "TradeState", "AccountBuilderDTO", "AccountBuilderReason")
    + ("AccountBuilderRemediation", "AccountBuilderState", "BuilderOnboardedDTO")
    + ("BuilderPrepareDTO", "BuilderReauthorizedDTO", "DirectCredentialsInput")
    + ("MiniAppSessionDTO", "OnboardingResult", "PositionPageDTO", "PositionProtectionState")
    + ("PositionSide", "PositionSummaryDTO", "ApplicationProtocol", "RISK_BASE", "RISK_MAX")
    + ("RISK_MIN", "RISK_PRESETS", "RISK_STEP", "AccessRequestStatus", "AccountOverview")
    + ("AsterState", "Confirmation", "ConfirmationAction", "CopyState", "DashboardDTO")
    + ("MiniAppAccessState", "MiniAppConnectionState", "NotificationSettingsDTO")
    + ("PermissionsState", "PermissionSummary", "ResumeContextDTO", "RiskCoverage", "RiskDTO")
    + ("RiskPreviewDTO", "RiskPreviewStep", "RiskUpdateInput", "SnapshotFreshness", "StatusDTO")
    + ("StatusReason", "StatusRemediation", "StatusState", "SystemState", "UserContext", "UserRole")
)
