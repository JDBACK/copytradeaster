"""Direct/Builder onboarding, Mini App session, and Account Builder DTOs."""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime
from decimal import Decimal
from enum import StrEnum

from copytradeaster.application.dto.status import (
    CopyState,
    MiniAppAccessState,
    MiniAppConnectionState,
    PermissionSummary,
)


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
    """Transport-neutral Mini App session result."""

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
    """Review payload shown to the user before the wallet signature."""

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
    """Authoritative Builder attestation verdict for the Account screen."""

    VERIFIED = "verified"
    EXPIRING = "expiring"
    STALE = "stale"
    BLOCKED = "blocked"
    UNAVAILABLE = "unavailable"
    NOT_APPLICABLE = "not_applicable"


class AccountBuilderReason(StrEnum):
    """Closed typed reason behind a non-verified attestation."""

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
    """Executable remediation set for the Account + Builder screen."""

    REFRESH = "refresh"
    REAUTHORIZE = "reauthorize"


@dataclass(frozen=True, slots=True)
class AccountBuilderDTO:
    """Public Account + Builder attestation contract (P2.6)."""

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
    """Safe result of a same-signer Builder re-approval (always paused)."""

    account_id: str
    account_masked: str
    signer_masked: str
    builder_name: str
    max_fee_rate: str
    agent_expires_at_ms: int
    paused: bool = True
    message: str | None = None


__all__ = [
    "AccountBuilderDTO",
    "AccountBuilderReason",
    "AccountBuilderRemediation",
    "AccountBuilderState",
    "BuilderOnboardedDTO",
    "BuilderPrepareDTO",
    "BuilderReauthorizedDTO",
    "DirectCredentialsInput",
    "MiniAppSessionDTO",
    "OnboardingResult",
]
