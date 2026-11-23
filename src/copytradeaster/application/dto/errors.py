"""Transport-neutral Stage 2 application error hierarchy."""

from __future__ import annotations

from copytradeaster.onboarding.errors import OnboardingErrorCode


class ApplicationError(Exception):
    """Base error safe to classify at a transport boundary."""

    public_code = "application_error"


class AuthorizationError(ApplicationError):
    public_code = "not_authorized"


class ValidationError(ApplicationError):
    public_code = "invalid_input"


class OnboardingApplicationError(ApplicationError):
    """Safe application-boundary classification for direct onboarding failures.

    The underlying onboarding service may know an exchange status code, but
    the Bot/Mini App boundary receives only this stable enum.  Presenters map
    it to localised, actionable copy and never parse exception strings.
    """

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
    """One opaque trade ref is missing, foreign, or outside the history scope.

    The same error covers all three cases so existence never leaks across
    accounts; the client shows one safe «unavailable» state with a way back.
    """

    public_code = "trade_unavailable"


class HistoryPageChangedError(ApplicationError):
    """The episode revision moved under an open fills page (C2, plan §23.3).

    The client must restart paging from the first page instead of continuing
    the stale cursor; retrying the same cursor can never succeed.
    """

    public_code = "history_page_changed"


class TradeSplitError(ApplicationError):
    """The requested ref split into several episodes (C2, plan §23.3).

    No single child is picked silently; the client must ask the user which
    surviving episode to open.
    """

    public_code = "trade_split"


class ServiceUnavailableError(ApplicationError):
    public_code = "service_unavailable"


class GlobalEmergencyActiveError(ServiceUnavailableError):
    """A latched global emergency blocks the operation (operator-only reset).

    Distinct public code so clients can explain the block honestly instead
    of a generic outage: the engine is up, but entries are closed by an
    explicit safety latch. Still a 503-class ServiceUnavailableError.
    """

    public_code = "global_emergency_active"


class GlobalPauseActiveError(ServiceUnavailableError):
    """The global admission gate is closed (operator-only resume).

    Distinct public code so clients can tell a closed gate from an outage.
    Still a 503-class ServiceUnavailableError.
    """

    public_code = "global_pause_active"


__all__ = [
    "ApplicationError",
    "AuthorizationError",
    "ConfirmationExpiredError",
    "GlobalEmergencyActiveError",
    "GlobalPauseActiveError",
    "HistoryPageChangedError",
    "NotReadyError",
    "OnboardingApplicationError",
    "ServiceUnavailableError",
    "StaleOperationError",
    "TradeSplitError",
    "TradeUnavailableError",
    "ValidationError",
]
