"""Application-level direct Aster V3 onboarding primitives."""

from .direct import EPHEMERAL_ACCOUNT_ID, DirectOnboardingService, validate_agent_permissions
from .errors import OnboardingError, OnboardingErrorCode
from .models import (
    AgentValidationSnapshot,
    DirectOnboardingConfig,
    DirectOnboardingRequest,
    DirectOnboardingResult,
    DirectPreflightResult,
    SignedReadBundle,
    mask_address,
)
from .preflight import (
    CLOCK_DRIFT_MAX_MS,
    MainnetPreflightReport,
    PreflightCheck,
    PreflightCommands,
    PreflightExchangeReads,
    PreflightSettings,
    run_mainnet_preflight,
)
from .providers import (
    ActivationCallback,
    EphemeralIdentityProvider,
    EphemeralKeyProvider,
    OnboardingStore,
    SignedReadClient,
)

__all__ = (
    ("AgentValidationSnapshot", "ActivationCallback", "DirectOnboardingConfig")
    + ("DirectOnboardingRequest", "DirectOnboardingResult", "DirectOnboardingService")
    + ("DirectPreflightResult", "EPHEMERAL_ACCOUNT_ID", "EphemeralIdentityProvider")
    + ("EphemeralKeyProvider", "CLOCK_DRIFT_MAX_MS", "MainnetPreflightReport")
    + ("PreflightCheck", "PreflightCommands", "PreflightExchangeReads", "PreflightSettings")
    + ("run_mainnet_preflight", "OnboardingError", "OnboardingErrorCode", "OnboardingStore")
    + ("SignedReadBundle", "SignedReadClient", "mask_address", "validate_agent_permissions")
)
