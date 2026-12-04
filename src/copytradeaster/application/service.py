"""Transport-neutral application service facade for Telegram and Mini App clients."""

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
    ACTIVITY_PAGE_SIZE,
    PERMISSION_TTL_SECONDS,
    TRADE_PAGE_SIZE,
    AuditMixin,
    _ConfirmationRecord,
    _maybe_await,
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
from copytradeaster.application.status import StatusMixin
from copytradeaster.logging_utils import log_control_audit
from copytradeaster.onboarding.models import DirectOnboardingRequest
from copytradeaster.storage import repositories as repos
from copytradeaster.storage.episodes import EpisodeRepository
from copytradeaster.storage.events import EventRepository
from copytradeaster.storage.history import HistoryRepository


class Stage2AccountLifecycle(Protocol):
    async def assert_safe_to_remove(self) -> None: ...
    async def publish_replacement(self, replacement: Any) -> None: ...
    async def unpublish_after_commit(self) -> None: ...


class Stage2RuntimeAdapter(Protocol):
    testnet: bool
    ready: bool

    async def is_account_registered(self, account_id: str) -> bool: ...
    async def account_version(self, account_id: str) -> str | None: ...
    async def recover_account_runtime(
        self, account_id: str, user_address: str, signer_address: str
    ) -> bool: ...
    async def cached_snapshot(self, account_id: str) -> Any | None: ...
    async def refresh_snapshot(self, account_id: str) -> Any: ...
    async def pause_account(self, account_id: str) -> None: ...
    async def resume_account(self, account_id: str) -> None: ...
    async def reconcile_account(self, account_id: str) -> None: ...
    async def reconcile_all(self) -> None: ...
    async def pause_entries(self, timeout_s: float = 5.0) -> None: ...
    async def resume_entries(self) -> None: ...
    async def reopen_entries_while_paused(self) -> None: ...
    async def refresh_agent_permission(self, account_id: str) -> repos.AgentValidation: ...
    async def refresh_builder_record(self, account_id: str) -> list[Any]: ...
    async def permission_override_allowed(self, account_id: str) -> bool: ...
    async def validate_resume_safety(self, account_id: str, snapshot: Any) -> None: ...
    def follower_lifecycle(
        self, account_id: str
    ) -> AbstractAsyncContextManager[Stage2AccountLifecycle]: ...
    async def commit_disconnect(self, account_id: str) -> None: ...
    async def build_replacement_runtime(
        self, account_id: str, request: DirectOnboardingRequest, preflight: Any
    ) -> Any: ...
    async def master_has_open_positions(self) -> bool: ...


class EmergencyControllerPort(Protocol):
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
        commands: repos.CommandRepo | None = None,
        basis: repos.SyncBasisRepo | None = None,
        trades: repos.CopyTradeRepo | None = None,
        reentry_prompts: repos.ReentryPromptRepo | None = None,
        testnet_check: bool | Callable[[], bool | Awaitable[bool]] | None = None,
        clock: Callable[[], datetime] | None = None,
        confirmation_ttl_seconds: float = 60.0,
        permission_ttl_seconds: int = PERMISSION_TTL_SECONDS,
        activity_page_size: int = ACTIVITY_PAGE_SIZE,
        trade_page_size: int = TRADE_PAGE_SIZE,
        on_access_revoked: Callable[[int], Awaitable[Any] | Any] | None = None,
        on_account_disconnected: Callable[[str], Awaitable[Any] | Any] | None = None,
    ) -> None:
        for ok, msg in (
            (runtime is not None, "runtime adapter is required"),
            (confirmation_ttl_seconds > 0, "confirmation TTL must be positive"),
            (permission_ttl_seconds > 0, "permission TTL must be positive"),
            (1 <= activity_page_size <= 100, "activity page size must be between 1 and 100"),
            (1 <= trade_page_size <= 50, "trade page size must be between 1 and 50"),
        ):
            if not ok:
                raise ValueError(msg)

        self._runtime, db = runtime, getattr(runtime, "db", None)
        for attr, val, rt_attr, cls in (
            ("_users", users, "users", repos.TelegramUserRepo),
            ("_accounts", accounts, "accounts", repos.AccountRepo),
            ("_settings", settings, "settings", repos.SettingsRepo),
            ("_validations", validations, "validations", repos.AgentValidationRepo),
            ("_outbox", outbox, "outbox", repos.NotificationOutboxRepo),
            ("_access_requests", None, "access_requests", repos.TelegramAccessRequestRepo),
            ("_episodes", episodes, None, EpisodeRepository),
            ("_user_events", user_events, None, EventRepository),
            ("_history", history, None, HistoryRepository),
            ("_commands", commands, None, repos.CommandRepo),
            ("_basis", basis, "basis", repos.SyncBasisRepo),
            ("_trades", trades, "trades", repos.CopyTradeRepo),
            ("_reentry_prompts", reentry_prompts, "reentry_prompts", repos.ReentryPromptRepo),
        ):
            res = val if val is not None else (getattr(runtime, rt_attr, None) if rt_attr else None)
            setattr(self, attr, cls(db) if res is None and db is not None else res)
        self._onboarding = onboarding or getattr(runtime, "onboarding", None)
        self._builder_onboarding = builder_onboarding
        self._emergency = emergency_controller or getattr(runtime, "emergency_controller", None)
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
        self._on_access_revoked = on_access_revoked
        self._on_account_disconnected = on_account_disconnected

    async def _invoke_hook(self, hook: Any, label: str, ident: Any) -> None:
        if hook is not None:
            try:
                await _maybe_await(hook(ident))
            except Exception as exc:
                log.warning("%s hook failed target=%s class=%s", label, ident, type(exc).__name__)

    async def _notify_access_revoked(self, user_id: int) -> None:
        await self._invoke_hook(self._on_access_revoked, "access revocation", user_id)

    async def _notify_account_disconnected(self, account_id: str) -> None:
        await self._invoke_hook(self._on_account_disconnected, "account disconnect", account_id)

    @staticmethod
    def _parse_admin_ids(value: Iterable[int] | str | None, runtime: Any) -> list[int]:
        if value is None:
            value = getattr(getattr(runtime, "cfg", None), "telegram_admin_ids", ())
        values: Iterable[Any] = (
            (re.split(r"[\s,]+", text) if (text := value.strip().strip("[]")) else ())
            if isinstance(value, str)
            else (value or ())
        )
        result: list[int] = []
        for item in values:
            try:
                parsed = -1 if isinstance(item, bool) else int(item)
            except (TypeError, ValueError) as exc:
                raise ValueError("admin IDs must be positive integers") from exc
            if parsed <= 0:
                raise ValueError("admin IDs must be positive integers")
            result.append(parsed)
        return list(dict.fromkeys(result))

    def _now(self) -> datetime:
        v = self._clock()
        return (v.replace(tzinfo=UTC) if v.tzinfo is None else v).astimezone(UTC)

    def _account_lock(self, account_id: str) -> asyncio.Lock:
        return self._mutation_locks.setdefault(account_id, asyncio.Lock())

    async def _call_optional(self, target: Any, name: str, *args: Any, **kwargs: Any) -> Any:
        method = None if target is None else getattr(target, name, None)
        return _MISSING if not callable(method) else await _maybe_await(method(*args, **kwargs))

    async def _call_required(self, target: Any, name: str, *args: Any, **kwargs: Any) -> Any:
        res = await self._call_optional(target, name, *args, **kwargs)
        if res is _MISSING:
            raise ServiceUnavailableError("required application operation is unavailable")
        if res is False:
            raise ServiceUnavailableError("application operation was not completed")
        return res

    async def _rt(self, name: str, *args: Any, **kwargs: Any) -> Any:
        return await self._call_required(self._runtime, name, *args, **kwargs)

    async def _patch_policy(self, account_id: str, **fields: Any) -> Any:
        return await self._call_required(self._settings, "patch_policy", account_id, **fields)

    @staticmethod
    def _require_method(target: Any, name: str) -> Callable[..., Any]:
        method = getattr(target, name, None)
        if not callable(method):
            raise ServiceUnavailableError("required application operation is unavailable")
        return method

    @staticmethod
    def _numeric_id(value: Any) -> int | None:
        return value if type(value) is int and value > 0 else None


__all__ = (
    "EmergencyControllerPort",
    "OnboardingPort",
    "ReentryCandidateDTO",
    "ReentryDecisionDTO",
    "Stage2AccountLifecycle",
    "Stage2RuntimeAdapter",
    "UserApplicationService",
    "log_control_audit",
)
