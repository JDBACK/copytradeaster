"""Shared transport-neutral Stage 2 application protocol."""

from __future__ import annotations

from typing import TYPE_CHECKING, Protocol

from copytradeaster.application.dto.admin import (
    AccessRequestDTO,
    AdminAccessRequestPage,
    AdminDashboardDTO,
    AdminFollowerPage,
    AdminUserPage,
)
from copytradeaster.application.dto.history import (
    ActivityFeedPage,
    ActivityFilter,
    ActivityPage,
    TradeDetailDTO,
    TradeEventsPage,
    TradeListPage,
)
from copytradeaster.application.dto.onboarding import (
    AccountBuilderDTO,
    BuilderOnboardedDTO,
    BuilderPrepareDTO,
    BuilderReauthorizedDTO,
    DirectCredentialsInput,
    MiniAppSessionDTO,
    OnboardingResult,
)
from copytradeaster.application.dto.positions import PositionPageDTO
from copytradeaster.application.dto.status import (
    Confirmation,
    ConfirmationAction,
    DashboardDTO,
    NotificationSettingsDTO,
    RiskDTO,
    RiskPreviewDTO,
    RiskUpdateInput,
    StatusDTO,
    UserContext,
)

if TYPE_CHECKING:
    from copytradeaster.application.reentry import ReentryCandidateDTO, ReentryDecisionDTO
    from copytradeaster.history.models import TradeResolutionDTO


class ApplicationProtocol(Protocol):
    """Shared application boundary; implementations live outside Telegram."""

    async def authorize(self, user_id: int, chat_id: int, chat_type: str) -> UserContext: ...

    async def access_request(self, user_id: int) -> AccessRequestDTO | None: ...

    async def submit_access_request(
        self,
        user_id: int,
        chat_id: int,
        *,
        username: str | None,
        display_name: str | None,
    ) -> AccessRequestDTO: ...

    async def activity(
        self, user_id: int, page: int = 0, filter: ActivityFilter = ActivityFilter.ALL
    ) -> ActivityPage: ...

    async def trades(
        self,
        user_id: int,
        *,
        period: str = "7d",
        cursor: str | None = None,
        limit: int | None = None,
        symbol: str | None = None,
    ) -> TradeListPage: ...

    async def trade(self, user_id: int, trade_ref: str) -> TradeDetailDTO | TradeResolutionDTO: ...

    async def trade_events(
        self,
        user_id: int,
        trade_ref: str,
        *,
        cursor: int = 0,
        limit: int | None = None,
        fills_cursor: str | None = None,
        events_cursor: int | str | None = None,
        fills_limit: int | None = None,
        events_limit: int | None = None,
    ) -> TradeEventsPage: ...

    async def activity_feed(
        self,
        user_id: int,
        *,
        filter: ActivityFilter = ActivityFilter.ALL,
        cursor: int | str | None = 0,
        limit: int | None = None,
    ) -> ActivityFeedPage: ...

    async def dashboard(self, user_id: int, refresh: bool = False) -> DashboardDTO: ...
    async def positions(self, user_id: int, refresh: bool = False) -> PositionPageDTO: ...
    async def status(self, user_id: int, refresh: bool = False) -> StatusDTO: ...
    async def risk(self, user_id: int) -> RiskDTO: ...
    async def risk_preview(self, user_id: int) -> RiskPreviewDTO: ...

    async def notification_settings(self, user_id: int) -> NotificationSettingsDTO: ...

    async def set_notifications(self, user_id: int, enabled: bool) -> NotificationSettingsDTO: ...

    async def connect_direct(
        self, user_id: int, credentials: DirectCredentialsInput
    ) -> OnboardingResult: ...

    async def replace_direct(
        self, user_id: int, credentials: DirectCredentialsInput
    ) -> OnboardingResult: ...

    async def miniapp_session(self, user_id: int) -> MiniAppSessionDTO: ...

    async def miniapp_recover_runtime(self, user_id: int) -> MiniAppSessionDTO: ...

    async def builder_prepare(self, user_id: int, user_address: str) -> BuilderPrepareDTO: ...

    async def builder_submit(
        self, user_id: int, pending_id: str, signature: str
    ) -> BuilderOnboardedDTO: ...

    async def builder_resume_attempt(self, user_id: int) -> BuilderOnboardedDTO: ...

    async def account_builder(self, user_id: int, refresh: bool = False) -> AccountBuilderDTO: ...

    async def builder_reauthorize_prepare(self, user_id: int) -> BuilderPrepareDTO: ...

    async def builder_reauthorize_submit(
        self, user_id: int, pending_id: str, signature: str
    ) -> BuilderReauthorizedDTO: ...

    async def update_risk(self, user_id: int, values: RiskUpdateInput) -> RiskDTO: ...

    async def pause(self, user_id: int) -> DashboardDTO: ...

    async def resume(
        self, user_id: int, confirmation: Confirmation | None = None
    ) -> DashboardDTO: ...

    async def begin_confirmation(
        self, user_id: int, action: ConfirmationAction, account_id: str | None = None
    ) -> Confirmation: ...

    async def confirm_action(self, user_id: int, confirmation: Confirmation) -> DashboardDTO: ...

    async def list_reentry_prompts(self, user_id: int) -> list[ReentryCandidateDTO]: ...

    async def confirm_reentry(self, user_id: int, token: str) -> ReentryDecisionDTO: ...

    async def skip_reentry(self, user_id: int, token: str) -> ReentryDecisionDTO: ...

    async def admin_dashboard(self, user_id: int) -> AdminDashboardDTO: ...

    async def admin_users(self, user_id: int, page: int = 0) -> AdminUserPage: ...

    async def admin_allow_user(self, user_id: int, target_user_id: int) -> AdminUserPage: ...

    async def admin_set_user_access(
        self, user_id: int, target_user_id: int, enabled: bool
    ) -> AdminUserPage: ...

    async def admin_access_requests(
        self, user_id: int, page: int = 0
    ) -> AdminAccessRequestPage: ...

    async def admin_decide_access(
        self, user_id: int, request_id: int, *, approve: bool
    ) -> AccessRequestDTO: ...

    async def admin_followers(self, user_id: int, page: int = 0) -> AdminFollowerPage: ...

    async def admin_reconcile(
        self, user_id: int, account_id: str | None = None
    ) -> AdminDashboardDTO: ...

    async def admin_pause(
        self, user_id: int, confirmation: Confirmation | None = None
    ) -> AdminDashboardDTO: ...

    async def admin_resume(
        self, user_id: int, confirmation: Confirmation | None = None
    ) -> AdminDashboardDTO: ...

    async def admin_emergency(
        self, user_id: int, confirmation: Confirmation | None = None
    ) -> AdminDashboardDTO: ...


__all__ = ["ApplicationProtocol"]
