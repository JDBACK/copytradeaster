"""Transport-neutral application service facade for Telegram and Mini App clients.

The service deliberately depends on small repository/runtime ports.  The
concrete use-case slices live in cohesive sibling modules inside
:mod:`copytradeaster.application`: ``audit``, ``access``, ``status``,
``dashboard``, ``builder_attestation``, ``history_views``,
``onboarding_flows``, ``controls``, and ``admin``.
"""

from __future__ import annotations

import asyncio
import re
from collections.abc import Awaitable, Callable, Iterable
from contextlib import AbstractAsyncContextManager
from datetime import UTC, datetime
from typing import Any, Protocol

from copytradeaster.application.access import AccessMixin
from copytradeaster.application.admin import AdminMixin
from copytradeaster.application.audit import (
    _MISSING,
    _SAFE_ERRORS,
    ACCESS_REQUEST_RETRY_COOLDOWN_SECONDS,
    ACTIVITY_PAGE_SIZE,
    ADMIN_PAGE_SIZE,
    BUILDER_EXPIRY_WARNING_MS,
    CONFIRMATION_TOKEN_MAX_BYTES,
    CONTROL_AUDIT_SPECS,
    MAINNET_REST_URL,
    MAINNET_WS_URL,
    MAX_CONFIRMATIONS_GLOBAL,
    MAX_CONFIRMATIONS_PER_USER,
    MAX_PENDING_ACCESS_REQUESTS,
    PERMISSION_TTL_SECONDS,
    ROUTINE_DEGRADED_GRACE_MS,
    ROUTINE_MAINTENANCE_PREFIXES,
    ROUTINE_MAINTENANCE_REASONS,
    TESTNET_PERMISSION_FALLBACK_TTL_SECONDS,
    TESTNET_REST_URL,
    TESTNET_WS_URL,
    TRADE_PAGE_SIZE,
    AuditMixin,
    _as_datetime,
    _ConfirmationRecord,
    _control_audit_boundary,
    _decimal_or_none,
    _int_or_none,
    _is_connectivity_error,
    _is_false,
    _is_routine_maintenance,
    _is_true,
    _maybe_await,
    _new_confirmation_token,
    _require_successful_control,
    _row_bool,
    _row_value,
    log,
)
from copytradeaster.application.builder_attestation import BuilderAttestationMixin
from copytradeaster.application.controls import ControlsMixin
from copytradeaster.application.dashboard import DashboardMixin
from copytradeaster.application.history_views import HistoryViewsMixin
from copytradeaster.application.models import ServiceUnavailableError
from copytradeaster.application.onboarding_flows import OnboardingFlowsMixin
from copytradeaster.application.reentry import (
    ReentryCandidateDTO,
    ReentryDecisionDTO,
    ReentryMixin,
)
from copytradeaster.application.status import STATUS_RULES, StatusMixin, StatusRule
from copytradeaster.logging_utils import log_control_audit, log_onboarding_audit
from copytradeaster.onboarding.models import DirectOnboardingRequest
from copytradeaster.storage.episodes import EpisodeRepository
from copytradeaster.storage.events import EventRepository
from copytradeaster.storage.history import HistoryRepository
from copytradeaster.storage.repositories import (
    AccountRepo,
    AgentValidation,
    AgentValidationRepo,
    CommandRepo,
    CopyTradeRepo,
    NotificationOutboxRepo,
    ReentryPromptRepo,
    SettingsRepo,
    SyncBasisRepo,
    TelegramAccessRequestRepo,
    TelegramUserRepo,
)


class Stage2AccountLifecycle(Protocol):
    """Locked account lifecycle used by replacement and disconnect.

    The concrete adapter owns the lock order (follower lock, then executor
    mutation lock).  ``assert_safe_to_remove`` is authoritative and must check
    flat positions, open orders, and in-flight journal work.  Publication is a
    compare-and-swap against the runtime captured by the context.
    """

    async def assert_safe_to_remove(self) -> None: ...

    async def publish_replacement(self, replacement: Any) -> None: ...

    async def unpublish_after_commit(self) -> None: ...


class Stage2RuntimeAdapter(Protocol):
    """Narrow runtime boundary for the transport-neutral application service.

    Every method has one meaning.  In particular, adapters must not implement
    these operations as optional no-ops: a missing method is an integration
    error and the service fails closed before changing durable state.
    """

    testnet: bool
    ready: bool

    async def is_account_registered(self, account_id: str) -> bool: ...

    async def account_version(self, account_id: str) -> str | None:
        """Return a safe version marker that changes with credential replacement."""

    async def recover_account_runtime(
        self,
        account_id: str,
        user_address: str,
        signer_address: str,
    ) -> bool:
        """Publish an enabled paused account after a prior activation failure."""

    async def cached_snapshot(self, account_id: str) -> Any | None: ...

    async def refresh_snapshot(self, account_id: str) -> Any: ...

    async def pause_account(self, account_id: str) -> None:
        """Drain admitted work after the application persisted account pause."""

    async def resume_account(self, account_id: str) -> None:
        """Reopen account admission after the application persisted resume."""

    async def reconcile_account(self, account_id: str) -> None: ...

    async def reconcile_all(self) -> None: ...

    async def pause_entries(self, timeout_s: float = 5.0) -> None:
        """Set global pause, close generation admission, and drain it."""

    async def resume_entries(self) -> None:
        """Reopen global generation admission after durable resume."""

    async def reopen_entries_while_paused(self) -> None:
        """Reopen reductions/protection while the durable entry gate stays false."""

    async def refresh_agent_permission(self, account_id: str) -> AgentValidation: ...

    async def refresh_builder_record(self, account_id: str) -> list[Any]:
        """Signed GET /fapi/v3/builder records for the current identity."""
        ...

    async def permission_override_allowed(self, account_id: str) -> bool: ...

    async def validate_resume_safety(self, account_id: str, snapshot: Any) -> None:
        """Accept managed bot state; reject manual/external state."""

    def follower_lifecycle(
        self, account_id: str
    ) -> AbstractAsyncContextManager[Stage2AccountLifecycle]: ...

    async def commit_disconnect(self, account_id: str) -> None:
        """Atomically disable policy/account, delete credentials, and cache."""

    async def build_replacement_runtime(
        self, account_id: str, request: DirectOnboardingRequest, preflight: Any
    ) -> Any: ...

    async def master_has_open_positions(self) -> bool: ...


class EmergencyControllerPort(Protocol):
    """The existing :class:`EmergencyController` public methods only."""

    async def emergency_account(
        self, account_id: str, *, operation_id: str | None = None
    ) -> Any: ...

    async def emergency_global(
        self, account_ids: Iterable[str], *, operation_id: str | None = None
    ) -> Any: ...


class OnboardingPort(Protocol):
    async def preflight(self, request: DirectOnboardingRequest) -> Any: ...

    async def onboard(self, request: DirectOnboardingRequest) -> Any: ...

    async def replace(self, request: DirectOnboardingRequest, *, preflight: Any) -> Any: ...


class UserApplicationService(
    AuditMixin,
    AccessMixin,
    StatusMixin,
    DashboardMixin,
    BuilderAttestationMixin,
    HistoryViewsMixin,
    OnboardingFlowsMixin,
    ControlsMixin,
    ReentryMixin,
    AdminMixin,
):
    """Shared use-case boundary with repeated authorization and ownership checks."""

    def __init__(
        self,
        runtime: Stage2RuntimeAdapter,
        *,
        admin_ids: Iterable[int] | str | None = None,
        users: Any | None = None,
        accounts: Any | None = None,
        settings: Any | None = None,
        validations: Any | None = None,
        outbox: Any | None = None,
        onboarding: Any | None = None,
        builder_onboarding: Any | None = None,
        emergency_controller: EmergencyControllerPort | None = None,
        episodes: EpisodeRepository | None = None,
        user_events: EventRepository | None = None,
        history: HistoryRepository | None = None,
        commands: CommandRepo | None = None,
        basis: SyncBasisRepo | None = None,
        trades: CopyTradeRepo | None = None,
        reentry_prompts: ReentryPromptRepo | None = None,
        testnet_check: bool | Callable[[], bool | Awaitable[bool]] | None = None,
        clock: Callable[[], datetime] | None = None,
        confirmation_ttl_seconds: float = 60.0,
        permission_ttl_seconds: int = PERMISSION_TTL_SECONDS,
        activity_page_size: int = ACTIVITY_PAGE_SIZE,
        trade_page_size: int = TRADE_PAGE_SIZE,
        on_access_revoked: Callable[[int], Awaitable[Any] | Any] | None = None,
        on_account_disconnected: Callable[[str], Awaitable[Any] | Any] | None = None,
    ) -> None:
        if runtime is None:
            raise ValueError("runtime adapter is required")
        if confirmation_ttl_seconds <= 0:
            raise ValueError("confirmation TTL must be positive")
        if permission_ttl_seconds <= 0:
            raise ValueError("permission TTL must be positive")
        if not 1 <= activity_page_size <= 100:
            raise ValueError("activity page size must be between 1 and 100")
        if not 1 <= trade_page_size <= 50:
            raise ValueError("trade page size must be between 1 and 50")

        self._runtime = runtime
        db = getattr(runtime, "db", None)
        self._users = users if users is not None else getattr(runtime, "users", None)
        self._accounts = accounts if accounts is not None else getattr(runtime, "accounts", None)
        self._settings = settings if settings is not None else getattr(runtime, "settings", None)
        self._validations = (
            validations if validations is not None else getattr(runtime, "validations", None)
        )
        self._outbox = outbox if outbox is not None else getattr(runtime, "outbox", None)
        self._access_requests = getattr(runtime, "access_requests", None)
        self._onboarding = (
            onboarding if onboarding is not None else getattr(runtime, "onboarding", None)
        )
        self._builder_onboarding = builder_onboarding
        self._emergency = (
            emergency_controller
            if emergency_controller is not None
            else getattr(runtime, "emergency_controller", None)
        )
        self._episodes = episodes
        self._user_events = user_events
        self._history = history
        self._commands = commands
        self._basis = basis if basis is not None else getattr(runtime, "basis", None)
        self._trades = trades if trades is not None else getattr(runtime, "trades", None)
        self._reentry_prompts = (
            reentry_prompts
            if reentry_prompts is not None
            else getattr(runtime, "reentry_prompts", None)
        )
        if db is not None:
            self._users = self._users if self._users is not None else TelegramUserRepo(db)
            self._accounts = self._accounts if self._accounts is not None else AccountRepo(db)
            self._settings = self._settings if self._settings is not None else SettingsRepo(db)
            self._validations = (
                self._validations if self._validations is not None else AgentValidationRepo(db)
            )
            self._outbox = self._outbox if self._outbox is not None else NotificationOutboxRepo(db)
            self._access_requests = (
                self._access_requests
                if self._access_requests is not None
                else TelegramAccessRequestRepo(db)
            )
            self._episodes = episodes if episodes is not None else EpisodeRepository(db)
            self._user_events = user_events if user_events is not None else EventRepository(db)
            self._history = history if history is not None else HistoryRepository(db)
            self._commands = commands if commands is not None else CommandRepo(db)
            self._basis = self._basis if self._basis is not None else SyncBasisRepo(db)
            self._trades = self._trades if self._trades is not None else CopyTradeRepo(db)
            self._reentry_prompts = (
                self._reentry_prompts
                if self._reentry_prompts is not None
                else ReentryPromptRepo(db)
            )
        self._admin_ids = frozenset(self._parse_admin_ids(admin_ids, runtime))
        self._testnet_check = testnet_check
        self._clock = clock or (lambda: datetime.now(UTC))
        self._confirmation_ttl = float(confirmation_ttl_seconds)
        self._permission_ttl = int(permission_ttl_seconds)
        self._activity_page_size = int(activity_page_size)
        self._trade_page_size = int(trade_page_size)
        self._confirmations: dict[str, _ConfirmationRecord] = {}
        self._confirmation_lock = asyncio.Lock()
        self._mutation_locks: dict[str, asyncio.Lock] = {}
        self._refresh_tasks: dict[str, asyncio.Task[Any]] = {}
        self._connectivity: dict[str, bool] = {}
        self._global_mutation_lock = asyncio.Lock()
        self._on_access_revoked = on_access_revoked
        self._on_account_disconnected = on_account_disconnected

    def set_revocation_hooks(
        self,
        *,
        on_access_revoked: Callable[[int], Awaitable[Any] | Any] | None = None,
        on_account_disconnected: Callable[[str], Awaitable[Any] | Any] | None = None,
    ) -> None:
        """Bind or clear live-session eviction hooks (SEC-02 Seam B)."""
        self._on_access_revoked = on_access_revoked
        self._on_account_disconnected = on_account_disconnected

    async def _notify_access_revoked(self, user_id: int) -> None:
        hook = self._on_access_revoked
        if hook is None:
            return
        try:
            await _maybe_await(hook(user_id))
        except Exception as exc:  # noqa: BLE001 - best-effort presentation eviction
            log.warning(
                "access revocation hook failed user_id=%s class=%s",
                user_id,
                type(exc).__name__,
            )

    async def _notify_account_disconnected(self, account_id: str) -> None:
        hook = self._on_account_disconnected
        if hook is None:
            return
        try:
            await _maybe_await(hook(account_id))
        except Exception as exc:  # noqa: BLE001 - best-effort presentation eviction
            log.warning(
                "account disconnect hook failed account_id=%s class=%s",
                account_id,
                type(exc).__name__,
            )

    @staticmethod
    def _parse_admin_ids(value: Iterable[int] | str | None, runtime: Any) -> list[int]:
        if value is None:
            value = getattr(getattr(runtime, "cfg", None), "telegram_admin_ids", ())
        if isinstance(value, str):
            value = value.strip().strip("[]")
            values: Iterable[Any] = () if not value else re.split(r"[\s,]+", value)
        else:
            values = value or ()
        result: list[int] = []
        for item in values:
            if isinstance(item, bool):
                raise ValueError("admin IDs must be positive integers")
            try:
                parsed = int(item)
            except (TypeError, ValueError) as exc:
                raise ValueError("admin IDs must be positive integers") from exc
            if parsed <= 0:
                raise ValueError("admin IDs must be positive integers")
            result.append(parsed)
        return list(dict.fromkeys(result))

    def _now(self) -> datetime:
        value = self._clock()
        if value.tzinfo is None:
            value = value.replace(tzinfo=UTC)
        return value.astimezone(UTC)

    def _account_lock(self, account_id: str) -> asyncio.Lock:
        lock = self._mutation_locks.get(account_id)
        if lock is None:
            lock = asyncio.Lock()
            self._mutation_locks[account_id] = lock
        return lock

    async def _call_optional(
        self,
        target: Any,
        name: str,
        *args: Any,
        **kwargs: Any,
    ) -> Any:
        if target is None:
            return _MISSING
        method = getattr(target, name, None)
        if method is None or not callable(method):
            return _MISSING
        return await _maybe_await(method(*args, **kwargs))

    async def _call_required(
        self,
        target: Any,
        name: str,
        *args: Any,
        **kwargs: Any,
    ) -> Any:
        result = await self._call_optional(target, name, *args, **kwargs)
        if result is _MISSING:
            raise ServiceUnavailableError("required application operation is unavailable")
        if result is False:
            raise ServiceUnavailableError("application operation was not completed")
        return result

    @staticmethod
    def _require_method(target: Any, name: str) -> Callable[..., Any]:
        method = getattr(target, name, None)
        if method is None or not callable(method):
            raise ServiceUnavailableError("required application operation is unavailable")
        return method

    @staticmethod
    def _numeric_id(value: Any) -> int | None:
        if isinstance(value, bool) or not isinstance(value, int) or value <= 0:
            return None
        return int(value)


__all__ = [
    "ACCESS_REQUEST_RETRY_COOLDOWN_SECONDS",
    "ACTIVITY_PAGE_SIZE",
    "ADMIN_PAGE_SIZE",
    "BUILDER_EXPIRY_WARNING_MS",
    "CONFIRMATION_TOKEN_MAX_BYTES",
    "CONTROL_AUDIT_SPECS",
    "EmergencyControllerPort",
    "MAINNET_REST_URL",
    "MAINNET_WS_URL",
    "MAX_CONFIRMATIONS_GLOBAL",
    "MAX_CONFIRMATIONS_PER_USER",
    "MAX_PENDING_ACCESS_REQUESTS",
    "OnboardingPort",
    "PERMISSION_TTL_SECONDS",
    "ReentryCandidateDTO",
    "ReentryDecisionDTO",
    "ROUTINE_DEGRADED_GRACE_MS",
    "ROUTINE_MAINTENANCE_PREFIXES",
    "ROUTINE_MAINTENANCE_REASONS",
    "STATUS_RULES",
    "Stage2AccountLifecycle",
    "Stage2RuntimeAdapter",
    "StatusRule",
    "TESTNET_PERMISSION_FALLBACK_TTL_SECONDS",
    "TESTNET_REST_URL",
    "TESTNET_WS_URL",
    "TRADE_PAGE_SIZE",
    "UserApplicationService",
    "_MISSING",
    "_SAFE_ERRORS",
    "_as_datetime",
    "_control_audit_boundary",
    "_decimal_or_none",
    "_int_or_none",
    "_is_connectivity_error",
    "_is_false",
    "_is_routine_maintenance",
    "_is_true",
    "_maybe_await",
    "_new_confirmation_token",
    "_require_successful_control",
    "_row_bool",
    "_row_value",
    "log",
    "log_control_audit",
    "log_onboarding_audit",
]
