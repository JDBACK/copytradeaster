"""Re-export facade for SQLite repositories and shared transaction helpers."""

from __future__ import annotations

from copytradeaster.storage import accounts as _acc
from copytradeaster.storage import onboarding_repos as _onb
from copytradeaster.storage import outbox_repo as _out
from copytradeaster.storage import sql_helpers as _sql
from copytradeaster.storage import sync_basis_repo as _sb
from copytradeaster.storage import telegram_users_repo as _tg
from copytradeaster.storage import trading_repos as _tr

AccountRepo, CredentialRepo, SettingsRepo = _acc.AccountRepo, _acc.CredentialRepo, _acc.SettingsRepo
AgentValidation, AgentValidationRepo = _onb.AgentValidation, _onb.AgentValidationRepo
BuilderOnboardingAttempt = _onb.BuilderOnboardingAttempt
BuilderOnboardingAttemptsRepo = _onb.BuilderOnboardingAttemptsRepo
NotificationOutboxRepo = _out.NotificationOutboxRepo
OwnershipConflictError = _sql.OwnershipConflictError
_as_iso, _now_iso = _sql.as_iso, _sql.now_iso
_conn_execute, _conn_fetchall = _sql._conn_execute, _sql._conn_fetchall
_conn_fetchone, _require_real_follower = _sql._conn_fetchone, _sql.require_real_follower
SyncBasisRepo = _sb.SyncBasisRepo
AccessRequestQueueFullError = _tg.AccessRequestQueueFullError
TelegramAccessRequestRepo, TelegramUserRepo = _tg.TelegramAccessRequestRepo, _tg.TelegramUserRepo
CommandRepo, CopyTradeRepo = _tr.CommandRepo, _tr.CopyTradeRepo
MasterEventRepo, NonceStore, OrderLinkRepo = _tr.MasterEventRepo, _tr.NonceStore, _tr.OrderLinkRepo
ReentryPromptRecord, ReentryPromptRepo = _tr.ReentryPromptRecord, _tr.ReentryPromptRepo
