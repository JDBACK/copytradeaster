"""Async repositories over the SQLite schema (backward-compatible facade)."""

from __future__ import annotations

from copytradeaster.storage.accounts import AccountRepo, CredentialRepo, SettingsRepo
from copytradeaster.storage.onboarding_repos import (
    AgentValidation,
    AgentValidationRepo,
    BuilderOnboardingAttempt,
    BuilderOnboardingAttemptsRepo,
)
from copytradeaster.storage.sql_helpers import (
    OwnershipConflictError,
    _as_iso,
    _conn_execute,
    _conn_fetchall,
    _conn_fetchone,
    _now_iso,
    _require_real_follower,
)
from copytradeaster.storage.telegram_repos import (
    AccessRequestQueueFullError,
    NotificationOutboxRepo,
    TelegramAccessRequestRepo,
    TelegramUserRepo,
)
from copytradeaster.storage.trading_repos import (
    CommandRepo,
    CopyTradeRepo,
    MasterEventRepo,
    NonceStore,
    OrderLinkRepo,
    ReentryPromptRecord,
    ReentryPromptRepo,
    SyncBasisRepo,
)

__all__ = [
    "AccessRequestQueueFullError",
    "AccountRepo",
    "AgentValidation",
    "AgentValidationRepo",
    "BuilderOnboardingAttempt",
    "BuilderOnboardingAttemptsRepo",
    "CommandRepo",
    "CopyTradeRepo",
    "CredentialRepo",
    "MasterEventRepo",
    "NonceStore",
    "NotificationOutboxRepo",
    "OrderLinkRepo",
    "OwnershipConflictError",
    "ReentryPromptRecord",
    "ReentryPromptRepo",
    "SettingsRepo",
    "SyncBasisRepo",
    "TelegramAccessRequestRepo",
    "TelegramUserRepo",
    "_as_iso",
    "_conn_execute",
    "_conn_fetchall",
    "_conn_fetchone",
    "_now_iso",
    "_require_real_follower",
]
