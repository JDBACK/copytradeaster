# CopyTradeAster Simplification Almanac

## Human summary

This almanac records the post-simplification layout of `copytradeaster` across backend Python, the Mini App SPA, operational scripts, test suites, and living documentation (`1e0316b` to `032391c` plus Wave 6 documentation). AI agents and maintainers use the reference sections below to place new code, reuse shared helpers, keep invariants intact, and sync separate downstream platform forks from simplified `main`.

| Bucket | Baseline files | Current files | Baseline LOC | Current LOC | Delta | Max single file |
|---|---:|---:|---:|---:|---:|---|
| `src_py` | 146 | 166 | 47,035 | 30,224 | -35.7% | 388 LOC (`application/engine.py`, `telegram/menu/views_user.py`) |
| `miniapp_prod` | 66 | 69 | 11,880 | 7,660 | -35.5% | 394 LOC (`miniapp/src/riskRulerController.ts`) |
| `miniapp_test` | 37 | 37 (+fixtures) | 8,850 | 5,592 (+168) | -36.8% | 1,196 LOC (`appShellKeepAlive.test.tsx`) |
| `tests_py` | 180 | 192 | 68,631 | 45,095 | -34.3% | 1,786 LOC (`tests/unit/application/test_service.py`) |
| `scripts` | 19 | 22 | 6,608 | 4,198 | -36.5% | 396 LOC (`scripts/_campaign_helpers.py`) |
| `docs_md` | 68 | 14 | 28,870 | 1,486 | -94.9% | 284 LOC (`docs/ARCHITECTURE.md`, excluding Almanac) |
| **Total** | **516** | **500 (+fixtures)** | **171,874** | **94,255** | **-45.2%** | Every prod file and script `<= 400 LOC` |

- **Preserved behavior**: all trading safety invariants, `SEC-01` through `SEC-18`, 65 SQLite migrations (`0..64`), 27 POST `/miniapp/api/*` routes, 4 Mini App root tabs, and 13 CLI subcommands remain unchanged, with 20 pre-mainnet defects fixed during simplification and final review.
- **Documentation reset**: reduced from 68 Markdown files (`28,870 LOC`) to 14 contradiction-free living files enforced by 3 automated doc gates; historical reports stay in git history, and all 50 visual PNG/template assets remain on disk.
- **Verification**: offline suites (`92%` coverage), `CT_LOAD=1` shadow profiles, live Aster Testnet E2E and 10-follower soak (`276/276 CONFIRMED`, `15/15 FLAT-ALL`), live Mini App security/CDP/Telegram checks, and doc gates all completed on `032391c`; exact suite pass counts live exclusively in [docs/ENGINE_TEST_STATUS_2026-08.md](ENGINE_TEST_STATUS_2026-08.md).
- **Downstream platforms**: separate platform forks (such as `pentagon-boost`) pull or rebase **from** simplified `main` into the downstream branch using Section 7; they do not merge into `main`.

---

## 1. Architecture and simplification principles

### 1.1 Module ceiling and split boundaries

Every production Python module in `src/copytradeaster/`, every Mini App production file in `miniapp/src/`, and every operational script in `scripts/` must stay at or below `400 LOC`. Split along domain seams rather than line counts:

- **Pure parsing, coercion, and guards**: isolate stateless validation, decimal/boolean coercion, and guard checks from I/O orchestrators (`domain/coercion.py`, `aster/requests.py`, `onboarding/validation.py`, `trading/target_guards.py`).
- **Lifecycle and steady-state loops**: separate one-shot startup/shutdown orchestration from steady-state loops (`trading/bootstrap.py` and `trading/sweep.py` split from `app.py`; `trading/recovery_boot.py` split from `trading/recovery.py`; `trading/delta_dispatcher.py` split from `trading/master_boundary.py`).
- **Storage by aggregate**: separate DDL/migrations (`storage/migrations.py`), coverage/allocation sub-repositories (`storage/history_coverage.py`, `storage/episode_allocations.py`, `storage/sync_basis_repo.py`), and Telegram/outbox repositories (`storage/telegram_users_repo.py`, `storage/outbox_repo.py`) from connection plumbing (`storage/database.py`).
- **Transport security and route dispatch**: isolate origin/host/IP/rate-limit middleware (`miniapp/security.py`) from JSON/session transport (`miniapp/transport.py`) and declarative endpoint tables (`miniapp/handlers_read.py`, `miniapp/handlers_write.py`).
- **CSS layering**: keep design tokens and base layout in `miniapp/src/index.css` and split feature styles into `miniapp/src/styles/{shell,screens,risk-history}.css` imported from `miniapp/src/main.tsx`.

### 1.2 Backward-compatibility re-export seams

Internal splits must keep existing public import paths stable so callers and downstream branches break as little as possible:

| Facade module | Re-exports from split module(s) |
|---|---|
| `src/copytradeaster/storage/database.py` | `MIGRATIONS`, `_ALLOWED_PRAGMA_TABLES` (from `storage/migrations.py`) |
| `src/copytradeaster/storage/telegram_repos.py` | `AccessRequestQueueFullError`, `TelegramUserRepo`, `TelegramAccessRequestRepo`, `NotificationOutboxRepo` |
| `src/copytradeaster/storage/trading_repos.py` and `storage/repositories.py` | `SyncBasisRepo` (from `storage/sync_basis_repo.py`) |
| `src/copytradeaster/logging_utils.py` | `log_onboarding_audit`, `log_control_audit` (from `audit_log.py`) |
| `src/copytradeaster/onboarding/common.py` | shared validation and submission helpers from `onboarding/validation.py` and `onboarding/submission.py` |
| `src/copytradeaster/miniapp/transport.py` | `RateLimitConfig`, `MiniAppRateLimiter`, `client_ip`, `host_matches_allowlist`, `is_loopback_host` from `miniapp/security.py` (import `security_hooks`, `has_proxy_headers`, and `normalize_origin` directly from `miniapp/security.py`) |
| `src/copytradeaster/application/models.py` | all 85 DTO/error exports (consolidated from removed `dto/{admin,errors,onboarding,positions}.py`) |
| `src/copytradeaster/trading/recovery.py` | `is_unknown_error`, `UNKNOWN_CODES`, `UNKNOWN_HTTP` aliased directly to `aster/requests.py` |

### 1.3 Deduplication, dispatch, and code hygiene

- **Declarative dispatch over repetitive handlers**: bind Telegram menu actions through `register_menu_action` in `telegram/routers/common.py`, Mini App POST endpoints through table specs in `miniapp/handlers_{read,write}.py`, Mini App resource fetchers through `RESOURCE_READERS` in `miniapp/src/resourceEntries.ts`, and Mini App screens through `ScreenFrame` + `useResourceScreen`.
- **Single source of truth for money, time, and errors**: use `_DecimalStrict` (`domain/models.py`) and `domain/coercion.py` everywhere; never use `float` for prices, quantities, balances, or fees; classify Aster unknown outcomes exclusively via `aster/requests.py:is_unknown_outcome`.
- **Comment and lint discipline**: keep only comments that explain non-obvious invariants, security boundaries, or exchange API quirks. Do not narrate code, do not add `# noqa` or `# type: ignore`, and require `uv run ruff check --extend-select RUF100 .`, `uv run ruff format --check .`, `cd miniapp && pnpm lint && pnpm build`, and all 3 doc gates to pass cleanly.
- **Test consolidation without weakening**: deduplicate fixtures into `tests/support/`, `tests/conftest.py`, `tests/testnet/support/`, and `miniapp/test/fixtures.ts`, and replace copy-pasted cases with `@pytest.mark.parametrize` while preserving 100% collected test parity, exception match patterns, and branch assertions.

---

## 2. File, module, and symbol migration map

Commit lineage on `refactor/massive-simplification` ahead of baseline `main` (`1e0316b`):

1. `2ac246c`: Mini App SPA core, screens, CSS, and tests (`-35.5%` prod LOC, `-37.2%` test LOC).
2. `e67814e`: Operational scripts deduplication (`-36.5%` LOC) and WS/RO/price fixes.
3. `cf1b365`: Backend Python simplification (`-35.8%` LOC, all 166 files `<= 388 LOC`).
4. `2f34f5b`: Python test suite fixture consolidation and parametrization (`-34.4%` LOC).
5. `ba57c3d`: Wave 7B live Testnet helper fixes (`PYTHONPATH` for subprocess test runners and list comprehension inside `everybody_flat`).
6. `032391c`: Opus pre-mainnet hardening (HTTP `502`/non-JSON `500` unknown outcomes, projector missing-`E` cutoff, and `BuilderWizard` 45s submit timeout with `pendingVerification`).
7. Wave 6 (docs): 68 to 14 living Markdown files (`-94.9%` LOC), doc-gate tightening, and this almanac.

### 2.1 Backend Python (`src/copytradeaster/`, 146 to 166 files)

#### Added modules (24)

| Added file | LOC | Split or extracted from | Parent before / after | Key exported symbols |
|---|---:|---|---|---|
| `domain/coercion.py` | 164 | Duplicated helpers across `domain/`, `aster/`, `application/`, `miniapp/` | New module | `parse_strict_decimal`, `decimal_or_none`, `parse_strict_bool`, `validate_evm_address`, `validate_builder_fee_rate`, `now_utc_iso`, `as_utc_datetime`, `as_utc_iso`, `maybe_await`, `BoundedTTLMap` |
| `audit_log.py` | 132 | `logging_utils.py` | `500 / 179` | `log_onboarding_audit`, `log_control_audit` |
| `aster/requests.py` | 215 | `aster/trading_api.py` | `752 / 333` | `AsterError`, `RateLimitError`, `is_unknown_outcome`, `PlaceOrderRequest`, `order_dto_from_request`, `wrap_transport_error`, `safe_json`, `order_id_params`, `history_params`, `iter_records` |
| `credentials/store.py` | 158 | `credentials/service.py` | `662 / 260` | `CommitMode`, `IdentityWrite`, `validate_commit_ownership`, `upsert_account_and_blob`, `upsert_policy_and_owner`, `upsert_agent_validation` |
| `master/events.py` | 183 | `master/projector.py` | `790 / 277` | `PROTECTIVE_EXEC_TYPES`, `event_identity`, `symbols_for_raw`, `handle_order_update`, `handle_account_update`, `handle_config_update`, `handle_margin_call` |
| `storage/migrations.py` | 262 | `storage/database.py` | `1,143 / 321` | `MIGRATIONS` (65 items, `0..64`), `ALLOWED_PRAGMA_TABLES`, index version constants |
| `storage/history_coverage.py` | 326 | `storage/history.py` | `1,050 / 313` | `HistoryConflictError`, `HistoryScope`, coverage and cursor queries |
| `storage/episode_allocations.py` | 326 | `storage/episodes.py` | `949 / 286` | `EpisodeRevisionConflict`, `StoredEpisode`, `AllocatedFill`, allocation queries |
| `storage/telegram_users_repo.py` | 302 | `storage/telegram_repos.py` | `935 / 10` | `AccessRequestQueueFullError`, `TelegramUserRepo`, `TelegramAccessRequestRepo` |
| `storage/outbox_repo.py` | 242 | `storage/telegram_repos.py` | `935 / 10` | `NotificationOutboxRepo` |
| `storage/sync_basis_repo.py` | 198 | `storage/trading_repos.py` | `712 / 274` | `SyncBasisRepo` |
| `trading/bootstrap.py` | 267 | `app.py` | `951 / 345` | `mainnet_preflight`, `bootstrap_position_modes`, `wait_for_stream_startup`, `start_app`, `stop_app_impl` |
| `trading/sweep.py` | 129 | `app.py` | `951 / 345` | `sync_shadow_marks`, `publish_system_state_change`, `sweep_snapshot_scope`, `record_sweep_failures`, `sweep_hold_reason`, `periodic_sweep` |
| `trading/coordinator_gates.py` | 131 | `trading/coordinator.py` | `1,087 / 302` | `CoordinatorGatesMixin` |
| `trading/coordinator_notify.py` | 139 | `trading/coordinator.py` | `1,087 / 302` | `callback_accepts_event`, `emit_notification`, `skip_episode_token`, `emit_skips`, `notify_command_results`, `handle_recompute_failure` |
| `trading/delta_dispatcher.py` | 79 | `trading/master_boundary.py` | `660 / 299` | `MasterIngestEnvelope`, `DeltaDispatcher` (`drain_and_fence`) |
| `trading/executor_orders.py` | 328 | `trading/executor.py` | `1,160 / 345` | `PreparedOrder`, `payload_for`, `with_coid`, `OrderSession` |
| `trading/recovery_boot.py` | 185 | `trading/recovery.py` | `717 / 249` | `resolve_set_leverage_boot`, `resolve_set_margin_type_boot`, `resolve_cancel_boot`, `resolve_boot_unknowns` |
| `trading/target_guards.py` | 127 | `trading/target_builder.py` | `691 / 338` | `filters_for`, `apply_operator_cap`, `liquidation_violated`, `entry_leverage_for_stop`, `stop_usable`, `effective_stop`, `target_stop_for_existing`, `authoritative_master_modes`, `isolated_margin_shortfall`, `flat_target` |
| `onboarding/submission.py` | 307 | `onboarding/common.py`, `builder.py` | `577 / 36` | `open_ephemeral_client`, `submit_approve_agent`, `recover_approval_sent`, `verify_agent_with_client`, `read_signed_bundle`, `activate_account`, `advance_builder_attempt`, `BuilderFlowBase` |
| `onboarding/validation.py` | 258 | `onboarding/common.py` | `577 / 36` | `normalize_address`, `validate_telegram_user_id`, `validate_master_not_same`, `check_identity_conflict`, `validate_agent_permissions`, `validate_builder_record`, `validate_direct_config`, `validate_builder_config`, `build_approve_agent_params`, `attempt_matches_config`, `verify_wallet_signature`, `validate_signed_bundle` |
| `application/confirmations.py` | 138 | `application/controls.py` | `650 / 314` | `ConfirmationsMixin` |
| `application/permissions.py` | 217 | `application/status.py`, `controls.py` | `676 / 268` | `PermissionsMixin` |
| `miniapp/security.py` | 241 | `miniapp/transport.py` | `778 / 295` | `has_proxy_headers`, `is_loopback_host`, `normalize_origin`, `host_matches_allowlist`, `client_ip`, `RateLimitConfig`, `MiniAppRateLimiter`, `security_hooks` |

#### Removed modules (4)

| Removed file | Baseline LOC | Replacement |
|---|---:|---|
| `application/dto/admin.py` | 90 | Consolidated into `application/models.py` (341 LOC) |
| `application/dto/errors.py` | 123 | Consolidated into `application/models.py` (341 LOC) |
| `application/dto/onboarding.py` | 162 | Consolidated into `application/models.py` (341 LOC) |
| `application/dto/positions.py` | 58 | Consolidated into `application/models.py` (341 LOC) |

Retained DTO modules: `application/dto/{__init__.py,history.py,protocol.py,status.py}`.

#### Major in-place backend reductions

| File | Before / after LOC | Primary structural change |
|---|---:|---|
| `telegram/routers/settings.py` | `535 / 193` | Declarative menu bindings via `register_menu_action` |
| `telegram/routers/admin.py` | `355 / 134` | Declarative admin callbacks via `register_menu_action` |
| `telegram/flow.py` | `638 / 307` | Collapsed duplicated FSM transitions and prompt cleanup |
| `telegram/menu/views_user.py` | `578 / 388` | Shared notice/card rendering helpers |
| `application/engine.py` | `675 / 388` | Unified startup/teardown lifecycle; fail-closed `_bind_revocation_hooks(suppress=False)` |
| `application/history_views.py` | `684 / 380` | Moved stateless cursor/symbol formatting helpers into `application/trade_views.py` |
| `application/onboarding_flows.py` | `665 / 362` | Shared prepare/confirm error mapping and validation flow |
| `application/builder_attestation.py` | `662 / 377` | Compacted attestation/reauth state assembly |
| `miniapp/handlers_read.py` | `259 / 94` | Table-driven read endpoint definitions |
| `miniapp/handlers_write.py` | `307 / 157` | Table-driven write endpoint definitions |
| `miniapp/live.py` | `545 / 289` | Extracted `MarkQuoteMixin` and compact stream lifecycle |
| `cli/main.py` | `528 / 340` | Shared `_booted_app` context manager across CLI subcommands |
| `trading/leverage.py` | `599 / 305` | Compacted generation tracking and catalog refresh |
| `trading/planner.py` | `508 / 300` | Tightened 9-rule DAG planner without changing priorities |
| `aster/shadow.py` | `547 / 306` | Compacted simulated fill and protection matching |
| `history/projection.py` and `accounting.py` | `552 / 341`, `531 / 334` | Removed redundant intermediate dicts and repeated decimal checks |

### 2.2 Mini App frontend (`miniapp/`, prod 66 to 69 files)

- **Added production files (4)**:
  - `miniapp/src/resourceEntries.ts` (118 LOC): `RESOURCE_KEYS`, `ResourceKey`, `ReadStrength`, `ResourceValues`, `HOME_REVALIDATE_MS`, `ACTIVITY_REVALIDATE_MS`, `PULL_REFRESH_KEYS`, `RESOURCE_TTL_MS`, `LIVE_ALLOWED_KEYS`, `RESOURCE_READERS`.
  - `miniapp/src/styles/shell.css` (209 LOC), `miniapp/src/styles/screens.css` (288 LOC), `miniapp/src/styles/risk-history.css` (343 LOC): split from `miniapp/src/index.css` (`1,618` to `372 LOC`), imported in `miniapp/src/main.tsx`.
- **Added shared test helper (1)**:
  - `miniapp/test/fixtures.ts` (168 LOC): shared auth, wallet, Telegram session, deferred/flush, and DTO factories used across Vitest suites (`37` test files reduced from `8,850` to `5,592 LOC`).
- **Removed production file, replaced helpers, and dead symbols**:
  - Removed `miniapp/src/notificationsView.ts` (9 LOC): its `failedCountTone` helper moved into `miniapp/src/statusTones.ts` (import `failedCountTone` from `./statusTones`).
  - Deleted 27 dead CSS classes, unused `--champagne-strong`, and 5 duplicate `prefers-reduced-motion` blocks from `index.css`.
  - Deleted 5 unused Stage-3-Part-2 exports from `activityView.ts`.
  - Replaced 3 active helper symbols (migrate downstream callers rather than deleting them): `strengthForMutation` is replaced by the `forceStrong` prop on `useResourceScreen` in `miniapp/src/useResource.ts` (required so post-ambiguity strong reads clear `useUnknownMutationResolver` locks), `useTransportStale` is replaced by `useResourceScreen` in `miniapp/src/useResource.ts`, and `normalizeFraction` was inlined into `miniapp/src/riskView.ts`.
- **Top Mini App reductions**: `resources.ts` (`716 / 336`), `api.ts` (`377 / 180`), `AccountBuilderScreen.tsx` (`373 / 183`), `SettingsScreen.tsx` (`301 / 115`), `types.ts` (`382 / 204`), `riskRulerController.ts` (`572 / 394`), `errors.ts` (`247 / 77`), `wallet.ts` (`356 / 190`), `live.ts` (`432 / 266`), `HomeScreen.tsx` (`356 / 198`), `AppShell.tsx` (`286 / 130`), `RiskScreen.tsx` (`330 / 180`), `ui.tsx` (`287 / 154`), `SystemStatusScreen.tsx` (`236 / 110`).

### 2.3 Operational scripts (`scripts/`, 19 to 22 files)

- **Added internal helper modules (3)**:
  - `scripts/_common.py` (336 LOC): DB `0600` helpers, read-only SQLite snapshot/cloning, testnet guards, Aster client opener, tick/step snapping, address masking, error redaction, order builders, account state audit.
  - `scripts/_campaign_helpers.py` (396 LOC): CLI args, symbol setup, trigger price math, master order submit/cancel, convergence waiters, journal health classification, flatten/cleanup/audit lifecycle (`run_campaign_cli`).
  - `scripts/_faucet_eip712.py` (227 LOC): wallet generation, EIP-712 `approveAgent` retry, testnet faucet claim retry, credit wait, validation builder.
- **Top script reductions**: `hybrid_load_test.py` (`1,214 / 327`), `provision_scale_testnet.py` (`1,119 / 360`), `testnet_soak.py` (`721 / 385`), `audit_miniapp_browser.mjs` (`542 / 234`), `dev-up.sh` (`396 / 182`), `probe_builder_fee_source.py` (`494 / 292`), `manual_master_order.py` (`339 / 182`), `preview_miniapp_engine.py` (`185 / 88`), `check_doc_facts.py` (`391 / 309`), `check_mark_stream.py` (`224 / 143`), `verify_menu_button.py` (`195 / 114`).

### 2.4 Python tests (`tests/`, 180 to 192 files)

- **Expanded root conftest**: `tests/conftest.py` (`38 / 147 LOC`) with `FakeClock`, `make_settings`, `make_init_data`, `auth_headers`, `db`, `fake_clock`, and `serialize_signed_campaign`.
- **Added shared support and conftest modules (12)**:
  - `tests/support/__init__.py` (24 LOC), `tests/support/app_fakes.py` (353 LOC), `tests/support/factories.py` (220 LOC), `tests/support/fakes.py` (371 LOC).
  - `tests/testnet/support/__init__.py` (7 LOC), `tests/testnet/support/live_acceptance.py` (233 LOC), `tests/testnet/support/live_matrix.py` (308 LOC), alongside existing `app_live.py` and `builder_live.py`.
  - `tests/unit/{cli,miniapp,onboarding,storage}/conftest.py` and `tests/unit/trading/_helpers.py` (557 LOC).

### 2.5 Documentation (`docs_md`, 68 to 14 files)

- **Deleted 55 obsolete Markdown files** (48 historical stage plans, old reviews, and closed handoff prompts deleted; 7 technical reports consolidated into living docs; full history stays in git).
- **Retained and tightened 13 living docs + added this almanac (14 total)**: indexed in [docs/AGENTS.md](AGENTS.md). Every pointer in `src/` docstrings to `docs/ARCHITECTURE.md` `§§1-20` stays valid.
- **Preserved all 50 visual assets**: `docs/reports/acceptance-p27/` (12 PNGs), `docs/reports/acceptance-s3/` (20 PNGs), `docs/reports/assets/stage3-mini-app/` (18 files).

---

## 3. Helper, dispatch, and test conventions

Reuse these helpers before writing new parsing, guard, UI, script, or test boilerplate.

### 3.1 Backend Python helpers

```python
# Coercion, address/fee validation, UTC time, bounded TTL cache
from copytradeaster.domain.coercion import (
    BoundedTTLMap,
    as_utc_datetime,
    as_utc_iso,
    decimal_or_none,
    maybe_await,
    now_utc_iso,
    parse_strict_bool,
    parse_strict_decimal,
    validate_builder_fee_rate,
    validate_evm_address,
)

# Strict money/qty Pydantic field type and formatting remain in domain/models.py:
from copytradeaster.domain.models import _DecimalStrict, format_money, parse_bool_flag

# Unified Aster errors, unknown-outcome classification, request builders
from copytradeaster.aster.requests import (
    AsterError,
    PlaceOrderRequest,
    RateLimitError,
    history_params,
    is_unknown_outcome,
    iter_records,
    order_dto_from_request,
    order_id_params,
    safe_json,
    wrap_transport_error,
)

# Telegram declarative menu action registration (used by routers/settings.py and routers/admin.py)
from copytradeaster.telegram.routers.common import MenuCall, register_menu_action

# Mini App security middleware and rate limiting
# (transport.py re-exports RateLimitConfig, MiniAppRateLimiter, client_ip, host_matches_allowlist, is_loopback_host;
#  import security_hooks, has_proxy_headers, and normalize_origin directly from miniapp.security)
from copytradeaster.miniapp.security import (
    MiniAppRateLimiter,
    RateLimitConfig,
    client_ip,
    has_proxy_headers,
    host_matches_allowlist,
    is_loopback_host,
    normalize_origin,
    security_hooks,
)

# CLI lifecycle context manager for DB + App commands
from copytradeaster.cli.main import _booted_app
```

- **Adding a Mini App POST endpoint**: register the route in `src/copytradeaster/miniapp/server.py` (`add_post("/miniapp/api/...")`), bind its handler in `handlers_read.py` (`build_read_handlers`) or `handlers_write.py` (`build_write_handlers`), add strict input validation (always guard `.isascii()` before `.isdigit()` and `isinstance(..., str)` before set membership), and update `EXPECTED_POST` in `scripts/check_doc_facts.py`.
- **Adding a Telegram router**: `telegram/runtime.py` registers routers in the order `access`, `reentry` (downstream), `common`, `flow`, `settings`, `admin`, `_create_fallback_router`. Because `common.py` defines `@router.message(StateFilter(None))` (`neutral_message`), place command-only / prefix-scoped routers without catch-alls (such as `/reentry`) **ahead of `common`** so idle commands are not swallowed, keep `common` (`/start`, `/menu`, `/cancel`, `/help`) ahead of `flow` so escape commands preempt FSM `StateFilter` text handlers and clear sensitive dialogue state, and keep `_create_fallback_router` last.
- **Adding a SQLite migration**: append to `MIGRATIONS` in `src/copytradeaster/storage/migrations.py`, add any new table name queried via `PRAGMA table_info(...)` to `ALLOWED_PRAGMA_TABLES` in the same file, and update `EXPECTED_MIGR` in `scripts/check_doc_facts.py`.

### 3.2 Mini App SPA helpers

```ts
// Resource registry, TTLs, and read functions
import {
  RESOURCE_KEYS,
  RESOURCE_READERS,
  RESOURCE_TTL_MS,
  PULL_REFRESH_KEYS,
  type ResourceKey,
  type ReadStrength,
  type ResourceValues,
} from './resourceEntries'

// Screen-level data binding + live subscription + self-heal
import { useResource, useResourceScreen, useLiveSnapshot, useScreenResources } from './useResource'
import { useSelfHeal, SELF_HEAL_BACKOFF_MS } from './useSelfHeal'

// Shared chrome and UI blocks
import { AccountBrand, ScreenFrame, TrustRail, ErrorBox, Sheet, Row, Check } from './components/ui'
import { RefreshArcIcon } from './components/icons'

// Typed API client and error predicates
import { api, post, ApiError, isAuthError, errorCodeOf } from './api'
import { failedCountTone, formatAge } from './statusTones'
```

- **`useResourceScreen` contract**: `useResourceScreen({ resources, key, enabled, active, foregroundSignal, forceStrong })` selects `weak` reads when `live.health === 'live'` (unless `forceStrong` is set) and returns `{ snapshot, refresh, live, transportUnhealthy, transportStale, railOwnsOutage }`. Pair with `<ScreenFrame title accountMasked environment onAccountClick loading skeletons error showErrorCode errorChildren>` for uniform header, skeleton, and error rendering.
- **`errorRevision` invariant**: `MiniAppResources` increments `errorRevision` only when a read settles with an error, and `useSelfHeal` keys its backoff timer on `errorRevision` (never on mark-price updates), so 1 Hz mark ticks never cancel armed retries.
- **No manual refresh buttons**: keep the live rail silent during healthy streaming; pull-down (`PullToRefresh`) is the only manual refresh path.

### 3.3 Operational script helpers

- Import shared DB/account/redaction functions from `scripts/_common.py` (`chmod_db_private`, `backup_sqlite`, `require_testnet`, `open_aster_client`, `read_source_account_readonly`, `clone_real_accounts_db`, `snap_down`, `snap_up`, `mask_address`, `sanitize_error_text`, `write_private_json`, `audit_account_state`).
- Import live campaign loops from `scripts/_campaign_helpers.py` (`add_campaign_args`, `prepare_symbol`, `submit_master_order`, `cancel_master_order`, `wait_until`, `follower_matches`, `follower_protection_complete`, `classify_journal_health`, `flatten_account`, `preflight`, `finalize_campaign`, `run_campaign_cli`).
- Import EIP-712 testnet wallet/faucet provisioning from `scripts/_faucet_eip712.py`.
- Always open source SQLite databases with `mode=ro` (`uri=True`) when cloning for previews or campaigns, and enforce `0o600` on every written DB or JSON artifact.

### 3.4 Test support helpers

- **Python unit and integration tests**: reuse `tests/conftest.py` (`FakeClock`, `make_settings`, `make_init_data`, `auth_headers`, `db`, `fake_clock`), `tests/support/app_fakes.py` (`StubSession`, `FakeApplication`), `tests/support/factories.py` (`make_fill`, `make_income_flow`, `make_position`, `make_position_state`, `make_action`, `make_open_action`, `make_close_action`, `make_stop_action`, `make_tp_action`, `make_account_row`, `make_agent_validation`, `make_agent_dto`, `make_builder_dto`, `make_balance_dto`, `make_aster_client`), and `tests/support/fakes.py` (`FakeRegistry`, `FakeCredentials`, `FakeCreds`, `FakeAccounts`, `FakeValidations`, `FakeOnboarding`, `FakeLifecycle`, `FakeEmergencyController`, `FakeRuntime`, `FakeHistoryRuntime`, `FakeResponse`, `FakeHTTP`, `FakeLimiter`, `FakeBuilderStore`, `FakeBuilderClient`).
- **Subsystem conftests and trading helpers**:
  - `tests/unit/cli/conftest.py`: `cli_env`, `run_cli`, `wallet_block`, `seed_cli_accounts`.
  - `tests/unit/miniapp/conftest.py`: `MiniAppFake`, `miniapp_client`, `fake_app`, `client`, `post_json`, `make_custom_init_data`, `ws_auth`, `assert_ws_closed`, `make_live_runtime`.
  - `tests/unit/onboarding/conftest.py`: `CountingBuilderStore`, `make_builder_config`, `sign_approve_agent`, `make_builder_service`, `make_reauth_ctx`.
  - `tests/unit/storage/conftest.py`: `apply_through`, `schema_names`.
  - `tests/unit/trading/_helpers.py`: `filters_provider`, `builder_row`, `direct_row`, `seed_builder_db`, action builders (`open_action`, `close_action`, `stop_action`, `tp_action`, `cancel_action`, `leverage_action`, `margin_action`), `plan_of`, `with_dependency`, `JournalClient`, `RoutingClient`, `StatefulRoutingClient`, `FakeLevClient`, `make_lev_manager`, `master_state`, `delta_of`, `build_journal_env`, `build_coordinator_env`, `build_recon_env`.
- **Signed Aster Testnet tests**: reuse `tests/testnet/support/live_acceptance.py` (`copy_sqlite`, `unknown_outcome`, `place`, `flatten`, `wait_flat`, `wait_qty`, `ensure_clean_accounts`, `live_app_stack`) and `tests/testnet/support/live_matrix.py` (`LiveMatrixSession`, `prepare_scratch`, `wait_for`, `wait_stable`, `open_master_leg`, `open_master_long`). Signed tests are serialized automatically by `serialize_signed_campaign` in `tests/conftest.py`.
- **Mini App Vitest tests**: import `AUTH`, `noop`, `TEST_USER`, `TEST_AGENT`, `TEST_BUILDER`, `deferred`, `flush`, `installJsdomPolyfills`, `installBackButton`, `installTelegramSession`, `applyLiveUpdate`, `mockWalletAdapter`, `mockShellApis`, and DTO factories (`makeSession`, `makeDashboard`, `makePosition`, `makePositionPage`, `makeActivityFeed`, `makeRisk`, `makeNotifications`, `makeStatus`, `makeAccountBuilder`, `makePrepare`, `makeTrade`, `makeMoney`) from `miniapp/test/fixtures.ts`.

---

## 4. Invariant, bug-fix, and formal proof contract

### 4.1 Preserved system invariants

Every simplification edit preserved all production safety contracts documented in [docs/ARCHITECTURE.md](ARCHITECTURE.md), [docs/EXTERNAL_FOLLOWER_CLOSE_POLICY.md](EXTERNAL_FOLLOWER_CLOSE_POLICY.md), and [docs/reports/PRE_MAINNET_AUDIT_REFACTOR_E2E_2026-11.md](reports/PRE_MAINNET_AUDIT_REFACTOR_E2E_2026-11.md):

1. **State replication, not command mirroring**: WebSocket deltas trigger fast recomputes; REST snapshots and periodic `Reconciler` sweeps remain authoritative (0 commands in steady state).
2. **Fail-closed startup and trading gates**: Stage-2 onboarding starts `PAUSED`; resuming requires `SystemState.READY`, fresh snapshot, and single-use confirmation token (TTL 60s); `resolve_boot_unknowns` blocks `READY` on unresolved in-flight journal commands; unknown leverage blocks `MARKET_OPEN` (`LEVERAGE_NOT_READY`) while allowing closes and cancels.
3. **ExecutionPlan DAG and margin safety**: `SET_MARGIN_TYPE` precedes `SET_LEVERAGE`, which precedes `MARKET_OPEN` via `depends_on_action_id`; unknown or conflicting master margin mode blocks new exposure; `ISOLATED` collateral enforces at least 2x fee-buffered stop loss plus liquidation guard; Multi-Assets mode is never auto-switched.
4. **Durable external-close latch (`#60` to `#62`)**: an authoritative follower `non-zero` to `flat` transition without a covering engine close or own protective fill latches the episode; same-episode manual reopens are flattened rather than adopted.
5. **Builder attribution**: `-5026` is the sole authoritative builder rejection code (entries fail closed; reductions execute a single `DIRECT` retry).
6. **Security (`SEC-01` through `SEC-18`)**: `AESGCM-v2` with AAD binding (v1 read fallback), `0700`/`0600` DB and WAL/SHM permissions, `access_enabled` enforcement with WS `4003` eviction, first-frame WS auth (`{"type":"auth","ticket":...}`), WYSIWYS EIP-712 validation, strict `CT_ALLOW_MAINNET=false` default, secret-safe logging, and `RLIMIT_CORE=(0, 0)`.
7. **Presentation isolation**: `FollowerSnapshotStore`, `MiniAppLiveHub`, on-demand private follower streams, and mark-price quotes never mutate trading targets, risk admission, or snapshot freshness.

### 4.2 Pre-mainnet bugs fixed during simplification and final review (20 fixes)

| ID | File(s) | Defect found | Verified fix |
|---|---|---|---|
| `BUG-01` | `master/events.py` | `ORDER_TRADE_UPDATE` filtered out `EXPIRED` protective SL/TP orders before `_update_protective()` | Added `PROTECTIVE_EXEC_TYPES = ("NEW", "CANCELED", "EXPIRED")` so expired protection clears immediately |
| `BUG-02` | `aster/trading_api.py` | `get_position_mode()` used `bool(val)` so string `"false"` evaluated to `True` | Switched to `parse_strict_bool` (maps `"false"` to `False` and rejects malformed values) |
| `BUG-03` | `master/events.py` | Non-order WS dedup key used `event_type:event_time`, dropping distinct frames in the same millisecond | Key now hashes canonical sorted payload (`f"{et}:{ts}:{sha256}"`) |
| `BUG-04` | `storage/accounts.py` | `set_flag("degraded", ...)` and `clear_degraded()` spanned multiple writes | Wrapped `set_flag`, `set_flags`, and `clear_degraded` in a single atomic `db.transaction()` |
| `GEM-07` | `aster/requests.py`, `trading/recovery.py` | Separate unknown-outcome tables risked drift between API client and boot recovery | Unified single source of truth (`recovery.is_unknown_error is trading_api.is_unknown_outcome`; `-4131` excluded) |
| `F1A` | `miniapp/src/{resourceEntries,resources,useSelfHeal,useResource}.ts` | 1 Hz mark-price ticks bumped revision and cancelled armed self-heal backoff timers | Added `errorRevision` incremented only on error settlement; `useSelfHeal` subscribes to `errorRevision` |
| `F1B` | `miniapp/src/useSelfHeal.ts` | `settledAt` and `failures` were skipped when effect was inactive | Updated `settledAt` and `failures` unconditionally before the `active` guard |
| `F2A` | `miniapp/src/{wizard.ts,screens/BuilderWizard.tsx}` | `approval_unknown` left the Builder wizard in a non-recoverable dead-end | Transitioned `approval_unknown` to `step: 'wallet'` for recovery |
| `F2B` | `miniapp/src/{wizard.ts,screens/BuilderWizard.tsx}` | `approval_signature_required` left stale `pendingVerification` state set | Cleared `pendingVerification` on `approval_signature_required` |
| `SCR-01` | `scripts/dev-up.sh` | Missing PID file made `kill_pf` return non-zero and abort `stop_instance` under `set -euo pipefail` | Made `kill_pf` return `0` when PID file is absent |
| `SCR-02` | `scripts/manual_master_order.py` | Missing ticker or non-200 HTTP fell back to fabricated `Decimal("65000")`; dead `Settings()` check in `cmd_open` | Fail closed on ticker error and removed unreachable check |
| `SCR-03` | `scripts/audit_miniapp_browser.mjs` | WebSocket close events were double-counted during churn checks | Deduplicated WebSocket close tracking per socket instance |
| `SCR-04` | `scripts/_common.py`, `scripts/hybrid_load_test.py` | Source DB clone opened source writable and ran `migrate()` on it | Opened source DB with `mode=ro` (`uri=True`) and enforced `0o600` on cloned DB |
| `NOTIF-01` | `notifications/worker.py` | `asyncio.shield(...)` in `_periodic_loop` leaked inner tasks and `_waiters` | Removed `asyncio.shield(...)` wrapper in periodic loop |
| `NOTIF-02` | `notifications/trade_cards.py` | `result_state == "net_complete"` with missing or non-finite `net` crashed or rendered invalid value | Added clean gross fallback in `_fmt_closed` |
| `ONB-01` | `onboarding/submission.py`, `onboarding/builder.py` | Interrupted reauth + disconnect blocked subsequent fresh onboarding via stale inflight reuse | Gated `can_reuse_inflight` with `not ex.pending_id.startswith(REAUTH_PENDING_PREFIX)` |
| `APP-01` | `application/engine.py` | Startup revocation-hook binding swallowed failures identically to teardown | Added `*, suppress: bool = False` to `_bind_revocation_hooks`; startup fails closed (`suppress=False`), teardown uses `suppress=True` |
| `SEC-11` | `miniapp/{handlers_read,transport}.py`, `application/{history_views,trade_views}.py` | Unhashable `period` lists or non-ASCII digits (`"\u00b2"`) raised HTTP 503 instead of 400 | Guarded `isinstance(period, str)` and `.isascii()` before `.isdigit()` so malformed inputs return HTTP 400 `invalid_input` |
| `TST-01` | `tests/testnet/support/live_acceptance.py`, `test_pre_mainnet_{master,limit}_live.py` | Premature inner `http`/`db` close, missing `mode=ro` + `0o600` in `copy_sqlite`, and client leaks on early skip | Removed premature inner closes, enforced `mode=ro` + `0o600` in `copy_sqlite`, and unified `live_app_stack` teardown |
| `OPUS-01` | `aster/requests.py` | HTTP `502` gateway errors and non-JSON HTTP `500` (`code == 0`) fell outside unknown-outcome reconciliation | Added `502` to `UNKNOWN_HTTP_STATUSES = {502, 503, 504}` and classified `code == 0` with `http_status == 500` as `UNKNOWN` so the executor reconciles on-exchange before retrying |
| `OPUS-02` | `master/projector.py` | Boundary-sensitive WS frames with missing or zero `E` bypassed the authoritative snapshot cutoff guard | Restored fail-closed `ts <= _authoritative_cutoff_ms` check on missing/zero `E`, marking affected symbols dirty and triggering authoritative rebuild |
| `OPUS-03` | `miniapp/src/api.ts`, `miniapp/src/screens/BuilderWizard.tsx` | `builderSubmit` timed out at 15s and returned to `review` without setting `pendingVerification`, trapping users in a re-sign loop when the server committed late | Passed `{ timeoutMs: 45_000 }` on `builderSubmit` and set `pendingVerification = true` on `timeout_error` or `network_error` so recovery verifies server status instead of re-signing |

Note: `F1A`/`F1B` and `F2A`/`F2B` are grouped as two Mini App pairs, giving 20 distinct defects fixed across backend, Mini App, scripts, and live test support.

### 4.3 Empirical Bend `2.0.40` evaluation and proof policy

An earlier November 2026 audit rejected Bend based on Bend 1 (`HVM2` 24-bit `u24`/`f24`). On `2026-12-04`, we re-evaluated actual Bend `2.0.40` (`2026-11-06`, commit `624dd9f4`, dependently-typed `BendTT`) empirically:

- **Runtime capability**: Bend `2.0.40` `Base` provides only unary `Nat`, `U32`, and `F32`. It lacks `Decimal`, `U64`, `I64`, TLS/HTTP/WebSocket/SQLite/crypto libraries, and Python FFI. An 8-decimal `BTCUSDT` price (`100000.12345678`) exceeds `U32` range by `2,328x`.
- **Measured Python hot-path speed**: Python 3.12 executes `entry_quantity` in `2.75 microseconds/call` and `build_plan` in `26.34 microseconds/call`. Throughput is bounded by Aster network I/O and the `2,400 weight/min` IP rate limit, not Python CPU.
- **Measured proof prototype**: a 12-law control-plane prototype (`919 LOC` of Bend) checked in `228.8 ms` median (`256.8 ms` with `--verdict`, output `ALL PROOFS CHECK`), compiled a `45 KB` native `oracle_bin` in `830 ms` that executed in `1 ms`, and rejected all 4 negative test files (`neg_bug`, `neg_open`, `neg_noimport`, `neg_unsafe`, `EXIT=1`).
- **Verdict (`REMOVE_STALE_BEND_REFS`)**: stale Bend guidance was removed from `AGENTS.md`. Python 3.12 with `_DecimalStrict` and `pytest` remains the sole production runtime and verification stack.
- **Re-adoption rule**: Bend proof modules (`LAWS.bend` + `PROOF.bend`) may be adopted later only if paired with a mandatory `pytest` differential oracle that runs the compiled `oracle_bin` against actual Python `planner.py`, `target_builder.py`, `executor.py`, and `external_close.py` so the proof model cannot drift from production code.

---

## 5. Verification matrix

Run every command matching the scopes you touched before finishing work. Authoritative suite pass counts are maintained exclusively in [docs/ENGINE_TEST_STATUS_2026-08.md](ENGINE_TEST_STATUS_2026-08.md).

### 5.1 Definition of Done by scope

| Scope touched | Required verification commands |
|---|---|
| Backend Python (`src/copytradeaster/`, `tests/`) | `uv run ruff check --extend-select RUF100 . && uv run ruff format --check .` and `uv run pytest -q -m "not testnet"` |
| Backend coverage check (pre-merge) | `uv run pytest -q -m "not testnet" --cov=src/copytradeaster` (documentary threshold `>= 87%`) |
| Shadow load scaling (`trading/`, `aster/shadow.py`, `master/`) | `CT_LOAD=1 uv run pytest tests/integration/test_shadow_scale.py` (`30x100` + `100x20`) |
| Mini App SPA (`miniapp/`) | `cd miniapp && pnpm lint && pnpm test && pnpm build` (verify `0` `.map` files in `miniapp/dist`) |
| Operational scripts (`scripts/`) | `uv run ruff check --extend-select RUF100 scripts/ && uv run ruff format --check scripts/` plus targeted unit tests |
| Documentation (`*.md`, `docs/`, `scripts/check_doc_*.py`) | `uv run python scripts/check_doc_links.py --strict && uv run python scripts/check_doc_budgets.py && uv run python scripts/check_doc_facts.py` |
| Signed Aster Testnet E2E (when authorized) | `CT_TESTNET=1 uv run pytest tests/testnet/ -v` and independent `FLAT-ALL` REST audit |
| Browser/CDP acceptance (running stack) | `node scripts/audit_miniapp_browser.mjs smoke|series|nested|jitter|churn|swipe|status|shot --init <stub.js>` |

### 5.2 Simplification campaign verification tracker (`032391c`, 2026-12-04)

| Wave | Gate | Status on `refactor/massive-simplification` | Authoritative log |
|---|---|---|---|
| Wave 7A | Offline Python suite + coverage (`92%`, `>= 87%` gate) + `ruff` + `RUF100` | PASS (`0` failed, `0` lint/format issues) | [docs/ENGINE_TEST_STATUS_2026-08.md](ENGINE_TEST_STATUS_2026-08.md) |
| Wave 7A | Shadow scale preflight (`CT_LOAD=1`, `30x100` and `100x20`) | PASS (both profiles green in `67.19s`) | [docs/ENGINE_TEST_STATUS_2026-08.md](ENGINE_TEST_STATUS_2026-08.md) |
| Wave 7A | Mini App `pnpm lint`, `pnpm test`, `pnpm build` | PASS (Oxlint `0/0`, Vitest `37/37` files, `0` `.map` files) | [docs/ENGINE_TEST_STATUS_2026-08.md](ENGINE_TEST_STATUS_2026-08.md) |
| Wave 7B | Signed Aster Testnet E2E (`32` files) + mark stream + 10-follower `SOLUSDT` soak + REST audit | PASS (`0` prod regressions, `STREAMING`, `276/276 CONFIRMED`, `3/3` faults, `15/15 FLAT-ALL`) | [docs/ENGINE_TEST_STATUS_2026-08.md](ENGINE_TEST_STATUS_2026-08.md) |
| Wave 7C | Live stack + HTTP/WS security (`10/10`) + Chromium CDP (`8/8`) + Chrome + Telegram `/menu` | PASS (`churn liveSockets=1`, `0` console/429/bot errors, `/menu` `<1s`) | [docs/ENGINE_TEST_STATUS_2026-08.md](ENGINE_TEST_STATUS_2026-08.md) |
| Wave 6 | Doc gates (`check_doc_links --strict`, `check_doc_budgets`, `check_doc_facts`) | PASS (`14` files, `8/8` budgets, `14/14` probes) | [docs/ENGINE_TEST_STATUS_2026-08.md](ENGINE_TEST_STATUS_2026-08.md) |

---

## 6. Doc-gate contract

Three stdlib-only scripts under `scripts/` enforce link integrity, context-window size budgets, and countable repo facts:

```bash
uv run python scripts/check_doc_links.py --strict
uv run python scripts/check_doc_budgets.py
uv run python scripts/check_doc_facts.py
```

### 6.1 Line budgets (`scripts/doc-budgets.json`)

| Document | Budget ceiling (LOC) | Purpose |
|---|---:|---|
| `AGENTS.md` | 80 | Root agent rules, invariants, and context pointers |
| `PRODUCT.md` | 110 | Product model, Telegram/Mini App split, UI principles |
| `docs/AGENTS.md` | 90 | Living documentation index and visual asset table |
| `docs/ARCHITECTURE.md` | 750 | Backend architecture (`§§1-20`, referenced by `src/` docstrings) |
| `docs/ENGINE_TEST_STATUS_2026-08.md` | 280 | Single home for live suite pass counts and bug registry |
| `miniapp/AGENTS.md` | 150 | Mini App architecture, live client, resource cache, and test contracts |
| `scripts/AGENTS.md` | 90 | Operational scripts, safety gates, DNS/DoH, and agent renewal |
| `tests/AGENTS.md` | 160 | Test suite contracts, fakes, `wallet.txt` format, and live protocol |

`docs/SIMPLIFICATION_ALMANAC.md` is intentionally excluded from `doc-budgets.json` so the Agent Reference can stay detailed, while `P-ALMANAC` enforces that the top `## Human summary` stays strictly below `50` lines above the first `---`.

### 6.2 Automated fact probes (`scripts/check_doc_facts.py`)

| Probe | Source of truth checked | What breaks it |
|---|---|---|
| `P-POST` | `src/copytradeaster/miniapp/server.py` (`add_post("/miniapp/api/`) | Route count differs from `EXPECTED_POST` (`27`) or any living doc states another route count |
| `P-PKG` | Directories under `src/copytradeaster/` | Package count differs from `EXPECTED_PKG` (`14`) or a package is missing from `docs/ARCHITECTURE.md` |
| `P-LINK` | `check_doc_links.check(strict=True)` across all 14 living docs | Missing `.md` target, repo-escaping link, or dead `#fragment` anchor |
| `P-CODEREF` | `docs/*.md` references in `src/` and `tests/` Python files | Code docstring or comment links to a deleted or renamed doc |
| `P-SINGLEHOME` | All standing docs except `ENGINE_TEST_STATUS_2026-08.md` | Any `<N> passed` test counter written outside `ENGINE_TEST_STATUS_2026-08.md` |
| `P-SYMBOL` | `src/**/*.py` and all standing docs | Reintroduction of forbidden OTOCO method names |
| `P-DOCMAP` | Every `.md` file under `docs/` | Any new doc in `docs/` not indexed in `docs/AGENTS.md` |
| `P-PNG` | `docs/reports/acceptance-s3/` (`20`) and `acceptance-p27/` (`12`) | Missing or unindexed visual acceptance screenshot |
| `P-ASSETS` | `docs/reports/assets/stage3-mini-app/` (`18`) | Missing or unindexed design reference asset |
| `P-SECTIONS` | `## <N>.` headings in `docs/ARCHITECTURE.md` (`20`) | Renumbered sections or stale `§§1-N` reference in `AGENTS.md` / `docs/AGENTS.md` |
| `P-MIGR` | AST length of `MIGRATIONS` in `src/copytradeaster/storage/migrations.py` (`65`) | Migration count differs from `EXPECTED_MIGR` or docs cite wrong `0..N` range |
| `P-CLI` | Top-level `sub.add_parser(` calls in `src/copytradeaster/cli/main.py` (`13`) | Subcommand count differs from `EXPECTED_CLI` or `AGENTS.md` count drifts |
| `P-TABS` | Root tab literals in `miniapp/src/navigation.ts` (`4`) | Tab count differs from `EXPECTED_TABS` or `AGENTS.md` / `miniapp/AGENTS.md` drifts |
| `P-ALMANAC` | `docs/SIMPLIFICATION_ALMANAC.md` divider line + pointers in `AGENTS.md` and `docs/AGENTS.md` | Human summary reaches `>= 50` lines above `---` or index pointer is removed |
| `P-LANG` | All standing docs and `.agents/skills/*/SKILL.md` outside fenced/inline code spans | Any Cyrillic prose outside backtick-quoted UI strings |

### 6.3 Checklist when adding new artifacts

- New package under `src/copytradeaster/`: document it in `docs/ARCHITECTURE.md` and update `EXPECTED_PKG` in `scripts/check_doc_facts.py`.
- New SQLite migration: append to `MIGRATIONS` in `src/copytradeaster/storage/migrations.py`, register any `PRAGMA` table in `ALLOWED_PRAGMA_TABLES`, update `EXPECTED_MIGR`, and update `AGENTS.md`, `docs/ARCHITECTURE.md`, and this almanac.
- New Mini App POST endpoint: add route in `miniapp/server.py`, bind in `handlers_{read,write}.py`, update `EXPECTED_POST` and doc references.
- New living doc under `docs/`: add a row in `docs/AGENTS.md` and verify `check_doc_links.py --strict`.

---

## 7. Downstream platform sync and porting playbook

### 7.1 Direction rule and branch topology

Separate downstream forks and platform projects built on top of `copytradeaster` do **not** merge into `main`. Sync flows strictly **from simplified `main` into each downstream branch**:

```text
main (pure copytradeaster, simplified)  --->  downstream platform branch (for example pentagon-boost)
```

Keep all 13 standing docs on `main` 100% pure `copytradeaster`. Only this section documents the downstream sync mechanics.

Observed local branch topology relative to baseline `1e0316b`:

- `feature/frontend` (`d6d5791`): already merged into `main` (`0` ahead, `102` behind); historical branch, no sync needed.
- Layered downstream platform stack rooted on `1e0316b`: `pentagon-boost` and `fix/pre-mainnet-hardening` sit at `20de657` (`28` commits ahead of `1e0316b`, `73` files, `+24,511 / -342 LOC`), while `feat/full-180h-campaign` extends `20de657` by 1 commit to `ec225ae` (`29` commits, `74` files, `+24,853 / -380 LOC`, adding `EX-1` isolated margin reduce floor cushion and `EX-2` transient idempotent GET retry):
  1. `feat/deposit-share-and-boost-mode` (`fc195f8`): deposit-share sizing and boost mode.
  2. `feat/signal-bridge-receiver` (`7425f57`): `src/copytradeaster/bridge/` receiver package (`__init__.py`, `protocol.py`, `server.py`, `source.py`).
  3. `feat/reentry-prompt` (`b453663`): downstream migration appended at index `65` (`reentry_prompts`), `application/reentry.py`, `telegram/routers/reentry.py`.
  4. `feat/pentagon-testnet-e2e` (`139d9bc`), `feat/mid-join-1to1-parity` (`f3eb391`), `feat/bridge-latency-squeeze` (`f4395b9`, adds `scripts/run_mainnet_pentagon_e2e.py`).
  5. `pentagon-boost` (`20de657`): Waves 1 to 5 downstream hardening (`E1-E11`, `EW2-1..6`, `EW3-1..2`, `EW4-1`, `EW5-1`).

### 7.2 Step-by-step sync procedure (`main` into downstream branch)

1. **Preflight and backup**: check out the downstream branch in its own worktree, verify `git status` is clean, back up `.env` (`0600`) outside the commit tree, and create a recovery tag (`git tag backup/pre-main-sync-$(date +%Y%m%d)`).
2. **Pull simplified `main`**: run `git merge --no-ff main` (preferred for shared or layered downstream branches to avoid rewriting downstream history; use `git rebase main` only on private single-branch stacks).
3. **Resolve split-file conflicts** using the hot-spot map in Section 7.3 below. Whenever a downstream hunk targets logic that moved to a new helper module on `main`, port the hunk into the new module rather than resurrecting code in the shrunk parent file.
4. **Preserve migration index isolation**: `main` owns indices `0..64` in `src/copytradeaster/storage/migrations.py`. Keep every downstream migration appended starting at index `65` in `storage/migrations.py` and add downstream `PRAGMA`-inspected tables (such as `reentry_prompts`) to `ALLOWED_PRAGMA_TABLES` in the same file.
5. **Preserve `main` pre-mainnet fixes**: during conflict resolution, never overwrite any of the 20 fixes in Section 4.2 (`BUG-01..04`, `GEM-07`, `F1A/B`, `F2A/B`, `ONB-01`, `APP-01`, `SEC-11`, `NOTIF-01/02`, `SCR-01..04`, `TST-01`, `OPUS-01..03`).
6. **Update downstream doc-fact constants**: only inside the downstream branch, update `scripts/check_doc_facts.py` (`EXPECTED_PKG` if adding `bridge/`, `EXPECTED_MIGR` if adding migrations beyond `0..64`) and document downstream packages in `docs/ARCHITECTURE.md` so all 3 doc gates stay green on the downstream branch.
7. **Run verification gates**: execute `ruff check --extend-select RUF100 .`, `ruff format --check .`, `uv run pytest -q -m "not testnet"`, `cd miniapp && pnpm lint && pnpm test && pnpm build`, and all 3 doc gates before running any downstream testnet campaign.

### 7.3 Hot-spot file conflict map (`1e0316b` to simplified `main`)

| File modified on downstream branch | New target file(s) on simplified `main` | Conflict resolution rule |
|---|---|---|
| `src/copytradeaster/trading/target_builder.py` | `trading/target_builder.py` (338L) + `trading/target_guards.py` (127L) | Put sizing/target assembly in `target_builder.py`; put pure guard predicates, stop usability, margin shortfall, and operator caps in `target_guards.py` |
| `src/copytradeaster/trading/coordinator.py` | `trading/coordinator.py` (302L) + `coordinator_gates.py` (131L) + `coordinator_notify.py` (139L) | Keep `DELTA_FANOUT_CONCURRENCY = 12` and fan-out orchestration in `coordinator.py`; place admission gates in `coordinator_gates.py` and skip/result notification logic in `coordinator_notify.py` |
| `src/copytradeaster/trading/external_close.py` | `trading/external_close.py` (143L) | Apply downstream SL/TP/liquidation provenance logic here; if the file approaches `400 LOC`, split provenance parsing into `trading/external_close_provenance.py` |
| `src/copytradeaster/storage/trading_repos.py` | `storage/trading_repos.py` (274L) + `storage/sync_basis_repo.py` (198L) | Port `sync_basis` queries into `sync_basis_repo.py` (`SyncBasisRepo` stays re-exported from `trading_repos.py` and `repositories.py`); place new downstream tables in their own `*_repo.py` module |
| `src/copytradeaster/storage/database.py` | `storage/database.py` (321L) + `storage/migrations.py` (262L) | Keep connection/WAL/transaction logic in `database.py`; append downstream migrations starting at index `65` in `migrations.py` and add new table names to `ALLOWED_PRAGMA_TABLES` |
| `src/copytradeaster/storage/history.py` | `storage/history.py` (313L) + `storage/history_coverage.py` (326L) | Keep fill/income writes in `history.py`; put coverage window and cursor queries in `history_coverage.py` |
| `src/copytradeaster/app.py` | `app.py` (345L) + `trading/bootstrap.py` (267L) + `trading/sweep.py` (129L) | Wire new runtime services in `app.py`; port startup/preflight/shutdown hooks into `trading/bootstrap.py` and periodic sweep adjustments into `trading/sweep.py` |
| `src/copytradeaster/trading/executor.py` | `trading/executor.py` (345L) + `trading/executor_orders.py` (328L) | Keep journal state transitions in `executor.py`; place order payload construction and `OrderSession` execution details in `executor_orders.py` |
| `src/copytradeaster/trading/recovery.py` | `trading/recovery.py` (249L) + `trading/recovery_boot.py` (185L) | Place boot-time unknown resolution in `recovery_boot.py`; reuse `aster/requests.py:is_unknown_outcome` without duplicating error code sets |
| `src/copytradeaster/trading/master_boundary.py` | `trading/master_boundary.py` (299L) + `trading/delta_dispatcher.py` (79L) | Port ingest envelope and coalescing/fencing hooks into `delta_dispatcher.py`; keep boundary transitions in `master_boundary.py` |
| `src/copytradeaster/master/projector.py` | `master/projector.py` (277L) + `master/events.py` (183L) | Put frame parsing and event dispatch in `master/events.py`; preserve `BUG-01` (`PROTECTIVE_EXEC_TYPES`), `BUG-03` (SHA-256 non-order dedup), and `OPUS-02` (fail-closed cutoff on missing/zero `E`) |
| `src/copytradeaster/aster/trading_api.py` | `aster/trading_api.py` (333L) + `aster/requests.py` (215L) | Put request builders and error classification in `requests.py`; preserve `BUG-02` (`parse_strict_bool` in `get_position_mode`) and `OPUS-01` (HTTP `502` and non-JSON `500` unknown outcomes) |
| `src/copytradeaster/domain/models.py` and `config.py` | `domain/models.py` (271L) + `domain/coercion.py` (164L) + `config.py` (284L) | Keep downstream domain dataclasses/enums in `models.py` and `CT_*` env fields in `config.py`; reuse `domain/coercion.py` for decimal/bool/TTL parsing |
| `src/copytradeaster/application/{service,adapters_runtime,engine}.py`, `dto/protocol.py` | Same paths (shrunk) + `confirmations.py`, `permissions.py` | Preserve `_MISSING` sentinel in `service.py`, keep `suppress=False` startup revocation binding in `engine.py`, and add new downstream use-case signatures to `dto/protocol.py` |
| `src/copytradeaster/telegram/runtime.py` and `routers/` | Same paths + `routers/common.py` (`register_menu_action`) | Register command-only downstream routers without catch-alls (such as `routers/reentry.py`) between `access` and `common` in `runtime.py` so `common.py`'s `StateFilter(None)` catch-all does not swallow `/reentry`, while `common` stays ahead of `flow` so `/start`, `/menu`, `/cancel`, and `/help` preempt active FSM states; use `register_menu_action` for menu callbacks |
| `tests/integration/fake_aster.py` and `scripts/check_doc_facts.py` | Same paths + `tests/support/` | Extend `fake_aster.py` without breaking existing `tests/support/` fakes; adjust `EXPECTED_PKG` / `EXPECTED_MIGR` in `check_doc_facts.py` strictly on the downstream branch |

### 7.4 Mandatory post-sync simplification checklist for downstream branches

Apply the same simplification standard from `main` to downstream-owned files immediately after syncing:

1. **Split downstream monoliths to `<= 400 LOC`**:
   - Decompose `src/copytradeaster/bridge/source.py` (`1,131 LOC` on `pentagon-boost`) into cohesive modules (for example transport/connection loop, payload normalization/parsing, and signal dispatch).
   - Decompose monolithic downstream E2E scripts such as `scripts/run_mainnet_pentagon_e2e.py` (`3,045 LOC`) by reusing `scripts/_common.py` and `scripts/_campaign_helpers.py` and extracting phase helpers.
2. **Adopt `main` shared helpers**: replace duplicated decimal/bool/TTL/order/DB helpers in downstream code with imports from `domain/coercion.py`, `aster/requests.py`, `scripts/_common.py`, and `scripts/_campaign_helpers.py`.
3. **Deduplicate downstream test suites**: migrate downstream unit and integration tests (`test_boost_mode_engine.py`, `test_pre_mainnet_hardening_e1_e11.py`, `test_pre_mainnet_hardening_ew2.py`, `test_signal_bridge_receiver.py`, `test_reentry_prompt.py`) onto `tests/conftest.py` and `tests/support/{app_fakes,factories,fakes}.py`, and parametrize repetitive scenario matrices with zero dropped test cases.
4. **Enforce clean hygiene and gates**: remove narrating comments, `# noqa`, and `# type: ignore`, keep downstream doc edits within `scripts/doc-budgets.json`, and pass every check in Section 5.1 before cutting a release or starting a live campaign.
