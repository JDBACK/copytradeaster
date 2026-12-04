"""Ordered append-only SQLite schema migrations (versions 0..65) and table allowlist."""

from __future__ import annotations

_CT, _CI, _AT = "CREATE TABLE IF NOT EXISTS", "CREATE INDEX IF NOT EXISTS", "ALTER TABLE"
_T, _I = "TEXT NOT NULL", "INTEGER NOT NULL"
_AE, _AES = "account_id, environment", "account_id, environment, symbol"
_SCOPE = f"account_id {_T} REFERENCES accounts(id), environment {_T}"
_UPD = f"updated_at {_I} CHECK(updated_at >= 0)"
_EP_REF = "REFERENCES follower_episode_refs(public_ref)"
_FILLS_DDL = (
    f"{_CT} follower_fills( {_SCOPE}, symbol {_T}, exchange_trade_id {_T}, order_id {_T},"
    f" side {_T}, position_side {_T}, qty {_T}, price {_T}, quote_qty {_T}, realized_pnl {_T},"
    f" commission {_T}, commission_asset {_T}, executed_at {_I},"
    f" PRIMARY KEY({_AES}, exchange_trade_id))"
)
_EVENTS_BASE = "'POSITION_OPENED','POSITION_INCREASED', 'POSITION_REDUCED','POSITION_CLOSED',"
_EVENTS_V1 = (
    f"{_EVENTS_BASE}'PROTECTION_SET','PROTECTION_CHANGED', 'PROTECTION_UNCONFIRMED',"
    "'RISK_CHANGED','COPY_PAUSED','COPY_RESUMED', 'CONNECTIVITY_LOST','CONNECTIVITY_RESTORED',"
    "'ENTRY_SKIPPED'"
)
_EVENTS_V2 = (
    f"{_EVENTS_BASE}'HISTORY_CORRECTED','PROTECTION_SET', 'PROTECTION_CHANGED',"
    "'PROTECTION_UNCONFIRMED','RISK_CHANGED','COPY_PAUSED', 'COPY_RESUMED','CONNECTIVITY_LOST',"
    "'CONNECTIVITY_RESTORED','ENTRY_SKIPPED'"
)
_HSS = "history_scope_state"


def _events_ddl(header: str, kinds: str) -> str:
    return (
        f"{header}( seq INTEGER PRIMARY KEY AUTOINCREMENT, event_ref {_T} UNIQUE, {_SCOPE},"
        f" trade_ref TEXT, kind {_T} CHECK(kind IN ({kinds})),"
        f" occurred_at {_I} CHECK(occurred_at >= 0), recorded_at {_I} CHECK(recorded_at >= 0),"
        f" facts {_T}, dedup_key {_T}, notify_eligible {_I} CHECK(notify_eligible IN (0,1)),"
        f" UNIQUE({_AE}, dedup_key))"
    )


def _dirty_min_ts(a: str) -> str:
    return (
        f"( SELECT MIN(ts) FROM ( SELECT MIN(f.executed_at) AS ts FROM follower_fills f"
        f" WHERE f.account_id={a}.account_id AND f.environment={a}.environment"
        f" AND f.symbol={a}.symbol UNION ALL"
        f" SELECT MIN(s.start_ms) AS ts FROM history_sync_state s"
        f" WHERE s.account_id={a}.account_id AND s.environment={a}.environment"
        f" AND s.symbol={a}.symbol AND s.stream='fills' AND s.state='complete' ))"
    )


MIGRATIONS: list[str | tuple[str, ...]] = [
    f"{_CT} schema_migrations( version INTEGER PRIMARY KEY,"
    f" applied_at {_T} DEFAULT (datetime('now')))",
    f"{_CT} accounts( id TEXT PRIMARY KEY, role {_T} CHECK(role IN ('master','follower')),"
    f" label {_T} UNIQUE, user_address {_T} UNIQUE, enabled {_I} DEFAULT 1,"
    f" created_at {_T} DEFAULT (datetime('now')))",
    f"{_CT} credentials( account_id TEXT PRIMARY KEY REFERENCES accounts(id),"
    f" encrypted BLOB NOT NULL, algo {_T} DEFAULT 'AESGCM-v1', updated_at {_T})",
    f"{_CT} copy_settings( account_id TEXT PRIMARY KEY REFERENCES accounts(id), risk_percent {_T},"
    f" max_leverage {_I}, max_entry_deviation_pct {_T},"
    f" risk_base {_T} DEFAULT 'available_balance', enabled {_I} DEFAULT 1,"
    f" allow_new_entries {_I} DEFAULT 1)",
    f"{_CT} master_events( id INTEGER PRIMARY KEY AUTOINCREMENT, event_type {_T}, event_time {_I},"
    f" received_at {_T}, raw {_T}, dedup_key {_T} UNIQUE, processed_at TEXT)",
    f"{_CT} copy_trades( trade_id INTEGER PRIMARY KEY AUTOINCREMENT, symbol {_T}, pos_side {_T},"
    f" opened_at {_T}, closed_at TEXT, master_event_id INTEGER,"
    f" status {_T} DEFAULT 'OPEN' CHECK(status IN ('OPEN','CLOSED','SKIPPED')))",
    f"{_CT} order_links( id INTEGER PRIMARY KEY AUTOINCREMENT,"
    f" trade_id INTEGER REFERENCES copy_trades(trade_id), account_id {_T}, kind {_T},"
    f" master_client_order_id TEXT, follower_client_order_id {_T},"
    f" created_at {_T} DEFAULT (datetime('now')), UNIQUE(account_id, follower_client_order_id))",
    f"{_CT} execution_commands( command_key TEXT PRIMARY KEY, account_id {_T}, trade_id INTEGER,"
    f" kind {_T}, payload {_T}, priority {_I} DEFAULT 1, status {_T}"
    " CHECK(status IN ('PENDING','SENDING','SUBMITTED','CONFIRMED','UNKNOWN','FAILED')),"
    f" attempts {_I} DEFAULT 0, last_error TEXT, client_order_id TEXT,"
    f" created_at {_T}, updated_at {_T})",
    f"{_CI} idx_commands_account_status ON execution_commands(account_id, status)",
    f"{_CT} nonce_store( signer_address TEXT PRIMARY KEY, last_nonce {_I}, updated_at {_T})",
    f"{_CT} app_state(key TEXT PRIMARY KEY, value {_T})",
    f"{_CT} sync_basis( account_id {_T}, symbol {_T}, pos_side {_T}, master_ref_abs {_T},"
    f" revision {_I} DEFAULT 0, issued_target TEXT, updated_at {_T},"
    " PRIMARY KEY(account_id, symbol, pos_side))",
    f"{_AT} accounts ADD COLUMN execution_mode {_T} DEFAULT 'REAL'"
    " CHECK(execution_mode IN ('REAL','SHADOW'))",
    f"{_AT} sync_basis ADD COLUMN zero_target {_I} DEFAULT 0",
    f"{_AT} copy_trades ADD COLUMN direction {_I} DEFAULT 0",
    f"{_AT} execution_commands ADD COLUMN operation_id TEXT",
    f"{_CT} telegram_users( telegram_user_id INTEGER PRIMARY KEY, chat_id {_I} UNIQUE,"
    f" account_id TEXT UNIQUE REFERENCES accounts(id), role {_T} CHECK(role IN ('USER','ADMIN')),"
    f" notifications_enabled {_I} DEFAULT 1, blocked_at TEXT,"
    f" created_at {_T}, updated_at {_T} )",
    f"{_CT} agent_validations( account_id TEXT PRIMARY KEY REFERENCES accounts(id),"
    f" signer_address {_T}, can_read {_I}, can_perp_trade {_I}, can_withdraw {_I}, expired_ms {_I},"
    f" ip_whitelist {_T}, status {_T}, checked_at {_T}, last_error_code TEXT )",
    f"{_CT} notification_outbox( id INTEGER PRIMARY KEY AUTOINCREMENT, event_key {_T},"
    f" telegram_user_id {_I} REFERENCES telegram_users(telegram_user_id), chat_id {_I},"
    f" account_id TEXT REFERENCES accounts(id), kind {_T},"
    f" severity {_T} CHECK(severity IN ('INFO','WARN','CRITICAL')), text {_T},"
    f" status {_T} CHECK(status IN ('PENDING','SENDING','SENT','FAILED')), attempts {_I} DEFAULT 0,"
    f" available_at {_T}, lease_until TEXT, claimed_by TEXT, last_error TEXT, created_at {_T},"
    f" updated_at {_T}, sent_at TEXT, UNIQUE(event_key, telegram_user_id) )",
    f"{_CI} idx_notification_outbox_status_available ON notification_outbox(status, available_at)",
    "CREATE UNIQUE INDEX IF NOT EXISTS idx_accounts_user_address_lower"
    " ON accounts(lower(user_address))",
    f"{_AT} telegram_users ADD COLUMN access_enabled {_I} DEFAULT 1",
    f"{_CT} telegram_access_requests( id INTEGER PRIMARY KEY AUTOINCREMENT,"
    f" telegram_user_id {_I}, chat_id {_I}, username TEXT, display_name TEXT,"
    f" status {_T} CHECK(status IN ('PENDING','APPROVED','REJECTED')),"
    f" requested_at {_T}, decided_at TEXT, decided_by INTEGER )",
    "CREATE UNIQUE INDEX idx_telegram_access_requests_pending_user"
    " ON telegram_access_requests(telegram_user_id) WHERE status='PENDING'",
    f"{_CI} idx_telegram_access_requests_status_id ON telegram_access_requests(status, id)",
    f"{_CT} builder_onboarding_attempts( pending_id TEXT PRIMARY KEY, telegram_user_id {_I} UNIQUE,"
    f" account_id {_T}, user_address {_T}, signer_address {_T}, encrypted_payload BLOB NOT NULL,"
    f" algo {_T} DEFAULT 'AESGCM-v1',"
    f" state {_T} CHECK(state IN ('PREPARED','APPROVAL_SENT','APPROVED','COMMITTED')),"
    f" approval_deadline_ms {_I}, agent_expires_at_ms {_I}, created_at {_T}, updated_at {_T},"
    " last_error_code TEXT )",
    f"{_CI} idx_builder_attempts_user ON builder_onboarding_attempts(telegram_user_id)",
    f"{_AT} accounts ADD COLUMN identity_source {_T} DEFAULT 'direct'"
    " CHECK(identity_source IN ('direct','builder'))",
    f"{_AT} accounts ADD COLUMN builder_address TEXT",
    f"{_AT} accounts ADD COLUMN builder_name TEXT",
    f"{_AT} accounts ADD COLUMN builder_max_fee_rate TEXT",
    f"{_AT} accounts ADD COLUMN builder_agent_expires_at_ms INTEGER",
    f"{_AT} accounts ADD COLUMN builder_verified_at TEXT",
    _FILLS_DDL,
    # S1.6 repair: pre-S1 DBs recorded ghost v33; recreate follower_fills before its indexes.
    _FILLS_DDL,
    f"{_CI} idx_follower_fills_order ON follower_fills({_AES}, order_id)",
    f"{_CT} follower_cash_flows( {_SCOPE}, income_type {_T}, tran_id {_T}, symbol {_T}, asset {_T},"
    f" amount {_T}, occurred_at {_I}, exchange_trade_id {_T},"
    f" PRIMARY KEY({_AE}, income_type, tran_id))",
    f"{_CI} idx_follower_cash_time ON follower_cash_flows({_AE}, occurred_at)",
    f"{_CT} history_sync_state( {_SCOPE}, stream {_T} CHECK(stream IN ('fills','income')),"
    f" symbol {_T}, start_ms {_I}, end_ms {_I} CHECK(end_ms >= start_ms),"
    f" state {_T} CHECK(state IN ('pending','complete','saturated')), checked_at INTEGER,"
    f" PRIMARY KEY({_AE}, stream, symbol, start_ms, end_ms))",
    f"{_CT} follower_order_observations( {_SCOPE}, symbol {_T}, order_id {_T},"
    f" client_order_id {_T}, command_key TEXT, kind {_T}, status {_T}, executed_qty {_T},"
    f" avg_price {_T}, observed_at {_I}, PRIMARY KEY({_AES}, order_id))",
    f"{_CT} history_order_checks( {_SCOPE}, command_key {_T}, checked_at {_I},"
    f" outcome {_T} CHECK(outcome IN ('observed','not_found')),"
    " PRIMARY KEY(account_id,environment,command_key))",
    f"{_CT} follower_episode_refs( public_ref TEXT PRIMARY KEY, {_SCOPE}, symbol {_T},"
    f" position_side {_T}, anchor {_T},"
    " UNIQUE(account_id,environment,symbol,position_side,anchor))",
    f"{_CT} follower_episodes( public_ref TEXT PRIMARY KEY {_EP_REF}, {_SCOPE}, symbol {_T},"
    f" position_side {_T}, opened_at INTEGER, closed_at INTEGER, revision {_I}, payload {_T})",
    f"{_CI} idx_episode_owned_time"
    " ON follower_episodes(account_id,environment,closed_at,opened_at,public_ref)",
    f"{_CT} follower_episode_aliases( alias_ref TEXT PRIMARY KEY {_EP_REF},"
    f" target_ref {_T} {_EP_REF}, CHECK(alias_ref != target_ref))",
    _events_ddl(f"{_CT} user_activity_events", _EVENTS_V1),
    f"{_CI} idx_user_events_feed ON user_activity_events({_AE}, seq)",
    f"{_CI} idx_user_events_trade ON user_activity_events({_AE}, trade_ref)",
    f"{_CT} history_capture_state( {_SCOPE}, symbol {_T},"
    " cap_start_ms INTEGER CHECK(cap_start_ms IS NULL OR cap_start_ms >= 0),"
    " cap_end_ms INTEGER CHECK(cap_end_ms IS NULL OR cap_end_ms >= 0),"
    f" last_error TEXT, {_UPD}, PRIMARY KEY({_AES}))",
    f"{_AT} notification_outbox ADD COLUMN trade_ref TEXT",
    f"{_AT} notification_outbox ADD COLUMN action TEXT",
    f"{_CI} idx_follower_fills_time ON follower_fills({_AES}, executed_at)",
    f"{_CT} {_HSS}( {_SCOPE}, symbol {_T},"
    f" facts_revision {_I} CHECK(facts_revision >= 0), {_UPD}, PRIMARY KEY({_AES}))",
    f"{_CT} history_projection_boundaries( {_SCOPE}, symbol {_T},"
    f" kind {_T} CHECK(kind IN ('origin','latest')), cutoff_ms {_I} CHECK(cutoff_ms >= 0),"
    f" mode {_T} CHECK(mode IN ('settled','partial')), seeds_json {_T},"
    f" coverage_revision {_I} CHECK(coverage_revision >= 0), version {_I} CHECK(version >= 1),"
    f" {_UPD}, PRIMARY KEY({_AES}, kind))",
    f"{_CT} follower_episode_resolutions( {_SCOPE}, symbol {_T}, ref {_T},"
    f" kind {_T} CHECK(kind IN ('canonical','alias','split','merge')), targets_json {_T},"
    f" reason {_T}, revision {_I} CHECK(revision >= 0), {_UPD}, PRIMARY KEY({_AE}, ref))",
    f"{_CT} follower_episode_allocations( {_SCOPE}, symbol {_T}, position_side {_T},"
    f" trade_ref {_T} {_EP_REF}, exchange_trade_id {_T},"
    f" role {_T} CHECK(role IN ('entry','exit','unknown')), allocated_qty {_T},"
    f" allocated_realized_gross {_T}, occurred_at {_I} CHECK(occurred_at >= 0),"
    f" PRIMARY KEY({_AE}, trade_ref, exchange_trade_id, role))",
    # SQLite cannot ALTER CHECK: rebuild user_activity_events atomically with parity guard.
    (
        "DROP TABLE IF EXISTS user_activity_events_new",
        _events_ddl("CREATE TABLE user_activity_events_new", _EVENTS_V2),
        f"INSERT INTO user_activity_events_new(seq, event_ref, {_AE}, trade_ref, kind, occurred_at,"
        f" recorded_at, facts, dedup_key, notify_eligible) SELECT seq, event_ref, {_AE}, trade_ref,"
        " kind, occurred_at, recorded_at, facts, dedup_key, notify_eligible"
        " FROM user_activity_events",
        "CREATE TEMP TABLE _c3_event_parity(ok INTEGER CHECK(ok))",
        "INSERT INTO _c3_event_parity(ok) SELECT (SELECT COUNT(*) FROM user_activity_events_new)"
        " = (SELECT COUNT(*) FROM user_activity_events)",
        "DROP TABLE user_activity_events",
        "ALTER TABLE user_activity_events_new RENAME TO user_activity_events",
        f"CREATE INDEX idx_user_events_feed ON user_activity_events({_AE}, seq)",
        f"CREATE INDEX idx_user_events_trade ON user_activity_events({_AE}, trade_ref)",
        "DROP TABLE _c3_event_parity",
    ),
    f"{_CT} user_event_delivery_state( {_SCOPE},"
    f" scanned_seq {_I} CHECK(scanned_seq >= 0), {_UPD}, PRIMARY KEY({_AE}))",
    (
        f"{_AT} {_HSS} ADD COLUMN dirty_from_ms INTEGER"
        " CHECK(dirty_from_ms IS NULL OR dirty_from_ms >= 0)",
        f"INSERT OR IGNORE INTO {_HSS}"
        "(account_id,environment,symbol,facts_revision,updated_at,dirty_from_ms) "
        f"SELECT q.account_id,q.environment,q.symbol,1,0,{_dirty_min_ts('q')} FROM ("
        " SELECT account_id,environment,symbol FROM follower_fills"
        " UNION SELECT account_id,environment,symbol FROM history_sync_state"
        " WHERE stream='fills' AND state='complete') q",
        f"UPDATE {_HSS} SET dirty_from_ms={_dirty_min_ts(_HSS)}"
        f" WHERE EXISTS (SELECT 1 FROM follower_fills f WHERE f.account_id={_HSS}.account_id"
        f" AND f.environment={_HSS}.environment AND f.symbol={_HSS}.symbol) OR EXISTS ("
        f" SELECT 1 FROM history_sync_state s WHERE s.account_id={_HSS}.account_id"
        f" AND s.environment={_HSS}.environment AND s.symbol={_HSS}.symbol"
        " AND s.stream='fills' AND s.state='complete')",
    ),
    f"{_AT} execution_commands ADD COLUMN recovery_context TEXT",
    (
        f"{_AT} sync_basis ADD COLUMN episode_trade_id INTEGER",
        f"{_AT} sync_basis ADD COLUMN last_observed_qty TEXT",
        f"{_AT} sync_basis ADD COLUMN last_engine_close_key TEXT",
        f"{_AT} sync_basis ADD COLUMN external_close_blocked {_I} DEFAULT 0",
        f"{_AT} sync_basis ADD COLUMN external_close_reason TEXT",
    ),
    (
        f"{_AT} execution_commands ADD COLUMN executed_qty TEXT",
        f"{_AT} sync_basis ADD COLUMN own_protective_filled {_I} DEFAULT 0",
    ),
    # Quarantine pre-#61 flat episodes with linked protection: prior FILLED checks were not stored.
    "UPDATE sync_basis SET external_close_blocked=1,"
    " external_close_reason='UPGRADE_FLAT_CAUSE_UNKNOWN'"
    " WHERE episode_trade_id IS NOT NULL AND last_observed_qty IS NOT NULL"
    " AND CAST(last_observed_qty AS REAL)=0 AND zero_target=0 AND external_close_blocked=0"
    " AND own_protective_filled=0 AND EXISTS ( SELECT 1 FROM copy_trades AS trade"
    " WHERE trade.trade_id=sync_basis.episode_trade_id AND trade.symbol=sync_basis.symbol"
    " AND trade.pos_side=sync_basis.pos_side AND trade.status='OPEN' )"
    " AND EXISTS ( SELECT 1 FROM order_links AS link"
    " WHERE link.trade_id=sync_basis.episode_trade_id AND link.account_id=sync_basis.account_id"
    " AND link.kind IN ('PLACE_STOP','PLACE_TP') )",
    f"{_AT} accounts ADD COLUMN builder_fee_policy TEXT",
    f"{_CI} idx_follower_cash_trade ON follower_cash_flows({_AE}, exchange_trade_id)",
    (
        f"{_AT} sync_basis ADD COLUMN own_protective_cause TEXT",
        f"{_AT} sync_basis ADD COLUMN own_protective_evidence TEXT",
        f"{_AT} sync_basis ADD COLUMN reentry_prompted_trade_id INTEGER",
        f"{_AT} sync_basis ADD COLUMN reentry_link_floor_id {_I} DEFAULT 0",
        f"{_AT} sync_basis ADD COLUMN reentry_ack_evidence TEXT",
        f"{_AT} sync_basis ADD COLUMN reentry_generation {_I} DEFAULT 0",
        f"{_CT} reentry_prompts( token TEXT PRIMARY KEY, account_id {_T},"
        f" telegram_user_id INTEGER, symbol {_T}, pos_side {_T}, trade_id {_I},"
        f" generation {_I} DEFAULT 0, cause {_T},"
        f" status {_T} DEFAULT 'PENDING'"
        " CHECK(status IN ('PENDING','CONFIRMED','SKIPPED','EXPIRED')),"
        f" leader_entry TEXT, leader_sl TEXT, leader_tp TEXT, deposit_share TEXT,"
        f" created_at {_T}, expires_at {_T}, decided_at TEXT, decided_by INTEGER,"
        " UNIQUE(account_id, symbol, pos_side, trade_id, generation))",
        f"{_CI} idx_reentry_prompts_account_trade"
        " ON reentry_prompts(account_id, symbol, pos_side, trade_id)",
    ),
]


def _mig_ver(needle: str) -> int:
    return next(
        v for v, s in enumerate(MIGRATIONS) if needle in (s if isinstance(s, str) else " ".join(s))
    )


CASEFOLD_ADDRESS_INDEX_VERSION = _mig_ver("idx_accounts_user_address_lower")
RECOVERY_CONTEXT_INDEX_VERSION = _mig_ver("ADD COLUMN recovery_context")
EXTERNAL_CLOSE_INDEX_VERSION = _mig_ver("ADD COLUMN external_close_blocked")

_PRAGMA_TABLES_RAW = (
    "schema_migrations accounts credentials copy_settings master_events copy_trades order_links "
    "execution_commands nonce_store app_state sync_basis telegram_users agent_validations "
    "notification_outbox telegram_access_requests builder_onboarding_attempts follower_fills "
    "follower_cash_flows history_sync_state follower_order_observations history_order_checks "
    "follower_episode_refs follower_episodes follower_episode_aliases user_activity_events "
    "history_capture_state history_scope_state history_projection_boundaries "
    "follower_episode_resolutions follower_episode_allocations user_event_delivery_state "
    "reentry_prompts"
)
ALLOWED_PRAGMA_TABLES: frozenset[str] = frozenset(_PRAGMA_TABLES_RAW.split())
