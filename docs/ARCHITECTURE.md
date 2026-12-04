# CopyTradeAster Architecture

This architecture covers the trading core, Telegram bot, Builder onboarding, and Telegram Mini App in a single process. All interfaces share one trading core; Strategy OCO/OTOCO orders are deliberately excluded from follower execution (§10). Live verification status and test suite counters live exclusively in [ENGINE_TEST_STATUS_2026-08.md](ENGINE_TEST_STATUS_2026-08.md).

System baseline:

- one master account;
- active fail-closed launch cap: 10 REAL followers (`CT_MAX_FOLLOWERS=10`); scaling to 30 through 100 followers requires separate load qualification;
- Python 3.12, async-first (`asyncio`, `httpx`, `aiosqlite`, `aiohttp`, `aiogram 3.30`);
- financial correctness takes priority over peak throughput;
- no microservices or extra infrastructure at current scale.

## 1. Architectural style

**Modular monolith, state reconciliation, and durable execution journal.**

One Python process and one SQLite WAL database with explicit package boundaries. Microservices, Kafka, RabbitMQ, Celery, Redis, Kubernetes, and CQRS frameworks are omitted until measurable scale demands them. Telegram, CLI, and Mini App act as outer interfaces around one trading core.

## 2. Core replication principle

The system replicates target **state**, not master commands.

```text
master event -> master state changed -> calculate follower target state
  -> compare actual vs target -> execute minimal diff -> verify / reconcile
```

WebSocket streams act as fast triggers, while authoritative REST snapshots, the durable execution journal, and periodic reconciliation restore exact state across duplicates, partial fills, network faults, and restarts.

## 3. Runtime flow

```text
ASTER MASTER -> UserStream (aster/user_stream.py) -> MasterProjector (master/)
  -> DeltaDispatcher -> Coordinator (trading/) -> RiskEngine (risk/)
  -> Planner (diff -> ExecutionPlan DAG) -> Executor (SQLite journal)
  -> AsterClient / ShadowExchange -> Reconciler (periodic REST sweep)
```

Alongside the trading pipeline runs the Mini App presentation layer (§20): `App` publishes each collected follower snapshot into process-local `FollowerSnapshotStore` (revision and UTC `captured_at`), and `MiniAppLiveRuntime` pushes safe invalidations to browser sessions over authenticated WebSocket. Follower private streams only trigger REST re-snapshots, and mark-price quotes update presentation PnL only; neither participates in admission, planning, or sizing.

## 4. Module boundaries

### `domain/`

Canonical models (`models.py`, `_DecimalStrict`) and shared coercion/caching helpers (`coercion.py`: `parse_strict_decimal`, `decimal_or_none`, `as_utc_datetime`, `maybe_await`, `BoundedTTLMap`). Never use `float` for prices, quantities, commissions, or margin. Shared formatting utilities (`format_money`, `parse_bool_flag`) live in `models.py`.

### `aster/`

Aster Futures V3 exchange adapter with zero copytrade or risk logic:

- `trading_api.py`, `requests.py`, and `models.py`: signed trading REST calls, response parsing, and error classification;
- `management_api.py`: `approveAgent` and legacy CLI `approveBuilder`, unknown-outcome classification;
- `user_stream.py`: listenKey lifecycle, keepalive, and backoff reconnect;
- `signing.py`: EIP-712 signing for two isolated contexts: trading (`chainId=1666` mainnet / `714` testnet) and registration (`chainId=56` BSC EVM; validator rejects all other values);
- `network_profile.py`: immutable network profile (`AsterNetworkProfile` with `aster_chain` `"Mainnet"`/`"Testnet"`, fail-closed check against mismatched URL/chain combinations);
- `rate_limits.py`: FIFO-serialized `SlidingWindowLimiter` weighted by Aster costs;
- `shadow.py`: in-memory `ShadowExchange` with O(1) order indexing and `margin_type` support for opt-in testnet load tests;
- `ports.py`: explicit `typing.Protocol` boundaries.

The signer nonce is persisted in SQLite (`NonceStore.next_nonce`) BEFORE sending a signed request and survives restarts. On retry after `502`/`503`/`504`, non-JSON `500`, or timeout (`MAX_ATTEMPTS=3`), exchange state is checked first by `clientOrderId`: `query_order`, then up to 3 `allOrders` reads plus `positionRisk` delta for MARKET (`open_orders` confirms only conditional `PLACE_STOP`/`PLACE_TP`).

### `master/`

`master/projector.py` (`MasterProjector`) and `master/events.py` normalize `UserStream` events, manage `copy_trades` episodes, and emit deltas to `DeltaDispatcher`. On live Aster, `ACCOUNT_UPDATE` can arrive ~7 ms before `ORDER_TRADE_UPDATE(x=TRADE)` with the same `E`; this lead is isolated in `_au_drift` and self-heals in `_apply_fill` without losing `dirty_symbols` during brownouts.

### `bridge/`

Downstream Signal Bridge v1 master ingestion (`CT_MASTER_SOURCE=signal_bridge`):

- `protocol.py` and `server.py`: Signal Bridge v1 wire contracts (`POST /bridge/v1/master-state`, `POST /bridge/v1/heartbeat`, `GET /bridge/v1/follower-snapshot`, `GET /bridge/v1/health`) with constant-time bearer auth on loopback;
- `source.py`, `heartbeat.py`, `projection.py`, `aliases.py`, and `runtime.py`: `SignalBridgeSource` monotonic `seq` reception, heartbeat staleness gating (`bridge_stale`), `copy_trades` episode syncing, symbol alias divisor/venue sanity guards with latched ratios, and `App` lifecycle wiring.

### `risk/`

Pure I/O-free risk math (`engine.py`, `account_budget.py`):

```text
risk_budget = available_balance * risk_percent
quantity = floor_to_step(risk_budget / (abs(entry - stop) + fee_and_slippage_per_unit))
```

Leverage governs margin and liquidation distance but does not change monetary risk to Stop.

- **Account budget (`risk/account_budget.py`)**: reserves aggregate mark-to-stop risk across all increases on the account (`CT_MAX_TOTAL_RISK_PCT`, default `0.10` of USDT equity) and caps margin at `80%` of available balance (`MARGIN_SAFETY=0.8`). Legs do not net, unconfirmed closes do not free reserve, and missing observable stops block growth.
- **Liquidation guard**: evaluated relative to current mark price (for LONG, dangerous when `liq <= mark` and `liq >= stop * (1 - 0.005)`; for SHORT, dangerous when `liq >= mark` and `liq <= stop * (1 + 0.005)`; equality is unsafe; entry gate enforces MMR buffer `0.01`).
- **Margin mode and `ISOLATED` collateral**: `CROSSED`/`ISOLATED` mode is read from authoritative master/follower `positionRisk` (including flat rows). Unknown or conflicting HEDGE master modes block new risk. Before entry, planner orders `SET_MARGIN_TYPE` -> `SET_LEVERAGE` -> `MARKET_OPEN`. An occupied symbol forbids mode switching, while growth in an already matching confirmed mode is allowed; reductions and protection run regardless of mismatch. For `ISOLATED`, entry and growth cap leverage at `floor(entry / (2 * |entry - stop| * (1 + fee_buffer)))` (initial collateral at least `2x` fee-buffered Stop risk; if even `1x` fails, entry is blocked), and post-fill verification checks actual `isolatedMargin` and `liquidationPrice` with protective flatten on violation. The core never switches account-wide Multi-Assets mode; exchange rejection `-4168` leaves entry blocked.

### `trading/`

Execution core:

- `coordinator.py`, `coordinator_gates.py`, `coordinator_margin.py`, `coordinator_notify.py`, `coordinator_reentry.py`, `snapshot_reader.py`, `target_builder.py`, `target_existing.py`, `target_deposit_share.py`, `target_deposit_share_existing.py`, `target_guards.py`, `external_close.py`, `external_close_provenance.py`, `post_execution.py`: recomputes affected followers (including 1:1 `deposit_share` sizing, isolated-margin EX-1 parity/cushion, external-close provenance, and re-entry/auto-reentry flows); snapshots read `positionRisk` first and then scoped `openOrders` (cutting weight from 50w to 11-14w), and `degraded` clears only on a full sweep;
- `planner.py`: pure diff of actual vs target into a minimal DAG (`ExecutionPlan`);
- `executor.py`, `executor_orders.py`, `recovery.py`, `recovery_boot.py`: durable journal execution, action dispatch, and unified `UNKNOWN` resolver for runtime and boot;
- `reconciler.py`, `sweep.py`: full periodic reconciliation sweep;
- `leverage.py` (`LeverageManager`): RAM control plane with global `leverageBracket` catalog and account-confirmed leverages (any confirmed leverage `<=` ceilings is ready; read-before-write avoids reverting stop-driven downshifts back to max; one `SET_LEVERAGE` per symbol using the minimum target across HEDGE legs);
- `registry.py` (`FollowerRegistry`): copy-on-write registry with lock-free reads;
- `master_boundary.py`, `delta_dispatcher.py`, `follower_lifecycle.py`, `bootstrap.py`: master boundaries (generations, async `on_master_critical`, `DeltaDispatcher` generation coalescing and `drain_and_fence`, fan-out semaphore `DELTA_FANOUT_CONCURRENCY = 12` in `coordinator.py`), follower lifecycle, and startup;
- `builder_attribution.py`, `snapshots.py` (`FollowerSnapshotStore`): Builder attribution and local presentation read store.

### `history/`

Durable import and projection of each follower's own history (`reader.py`, `sync.py`, `backfill.py`, `capture.py`, `projector.py`, `projection.py`, `replay.py`, `reconcile.py`, `snapshot.py`, `protection.py`, `accounting.py`, `builder_fee_proof.py`, `event_builder.py`, `models.py`, `composition.py`, `worker.py`).

Fill imports and coverage updates run in one transaction, incrementing `facts_revision` and advancing `dirty_from_ms`. Episode/event/boundary publication uses CAS transactions; `public_ref` stays stable across continuations, restarts, and backfills. `HistoryWorker` runs `fills (0)` -> `income (1)` -> `capture (2)` so closed trade cards wait for commission imports.

### `storage/`

SQLite WAL (`busy_timeout=30000`, `PRAGMA synchronous=FULL`, `0700`/`0600` permissions, cross-process `sync_basis` cache invalidation via `PRAGMA data_version`).

- `migrations.py`: 66 migrations (0-based indices `0..65`, with downstream migration `65` adding `reentry_prompts` and `sync_basis` reentry columns) and allowlist `ALLOWED_PRAGMA_TABLES` (re-exported as `_ALLOWED_PRAGMA_TABLES` in `database.py`);
- `database.py`: async context manager `Database` and `Database.write_lock`;
- `repositories.py` (facade) over `accounts.py`, `trading_repos.py`, `sync_basis_repo.py`, `reentry_repo.py`, `telegram_users_repo.py`, `outbox_repo.py`, `onboarding_repos.py`, `telegram_repos.py`, `history.py`, `history_coverage.py`, `episodes.py`, `episode_allocations.py`, `events.py`, `sql_helpers.py`.

### `credentials/`

Encryption and signer cache (`crypto.py`, `service.py`, `store.py`). Credentials and `builder_onboarding_attempts` use `AESGCM-v2` with AAD (`copytradeaster:credentials:v2:<account_id>` and `copytradeaster:builder_attempt:v2:<uid>:<pending_id>`; `AESGCM-v1` read fallback preserved). `signer_address` is cached in memory (0 per-request ECDSA).

Builder onboarding uses 4 states (`PREPARED`, `APPROVAL_SENT`, `APPROVED`, `COMMITTED`) in `builder_onboarding_attempts`: `APPROVAL_SENT` fails closed on transport/5xx/unknown and recovers via signed `GET /agent` without a second wallet signature (expired `approval_deadline_ms` with no Agent rolls back to `PREPARED`). Builder commit is atomic (`credentials`, `agent_validations`, `identity_source=builder`, snapshot) with `account_version` race protection; disconnect is local (no remote revoke claimed); reauthorization reuses the same signer and leaves the account paused.

### `onboarding/`

Two adapters for acquiring `TradingIdentity` (`direct.py`, `builder.py`, `builder_reauth.py`, `common.py`, `preflight.py`, `submission.py`, `validation.py`, `errors.py`, `models.py`, `providers.py`). Direct onboarding is Testnet-only, two-phase (signed preflight strictly before commit, always published paused), and surfaces only typed `OnboardingErrorCode` values without raw exchange payloads. Mini App Builder onboarding uses one combined `POST /fapi/v3/approveAgent` (`signature_plan=combined_approve_agent`, chainId 56).

### `notifications/`

`NotificationRouter` (`router.py`) writes idempotently to the SQLite outbox (`delivery.py`), and `TelegramOutboxWorker` (`worker.py`) delivers independently with lease/retry/backoff, `access_enabled=1` filtering, and 403 isolation (`console.py`, `formatter.py`, `trade_cards.py`, `money.py`, `models.py`, `protocol.py`). A durable user-event consumer with per-scope cursor and rollout floor turns history events into notifications and cards (`format_user_event` hides internal engine codes and translates `SkipReason` into Russian UI copy). Closed cards rerender at send time with proven net PnL via `SqliteEpisodeMoneyReader`.

### `miniapp/`

aiohttp transport mounted at `/miniapp/` (`server.py` registers 27 POST `/miniapp/api/*` routes and `GET /miniapp/api/live`; split across `transport.py`, `security.py`, `handlers_read.py`, `handlers_write.py`, `ws.py`, `live.py`, `live_hub.py`, `live_quotes.py`). Enforces strict HMAC `initData`, loopback/no-proxy dev session (`CT_MINIAPP_DEV_UNSIGNED`, fail-closed), CSP `frame-ancestors`, HSTS, `Permissions-Policy`, `CORP`, `no-store` on API responses (including `HTTPException`), `Host` allowlist, dotfile `404`, and multi-tier HTTP rate limiting. Handlers call only `UserApplicationService`.

### `application/` and `telegram/`

`UserApplicationService` (`service.py` plus `access`, `admin`, `audit`, `builder_attestation`, `confirmations`, `control`, `controls`, `dashboard`, `history_views`, `onboarding_flows`, `permissions`, `status`, `trade_views`, `dto/{history,protocol,status}.py`, `models.py`, `adapters.py`, `adapters_onboarding.py`, `adapters_runtime.py`, `engine.py`) is the single business boundary for Telegram, Mini App, and CLI. Followers can change only `risk_percent`; `GLOBAL_EMERGENCY` is admin-only.

The `telegram/` package (`runtime.py`, `middleware.py`, `access.py`, `confirmations.py`, `flow.py`, `menu/{callbacks,engine,sessions,views_user,views_admin,views_onboarding}.py`, `routers/{access,common,reentry,settings,admin}.py`) depends only on `ApplicationProtocol`. aiogram 3.30 conventions: one editable inline dashboard using typed `CallbackData` (64-byte callback limit, 4096-char text limit), short `StatesGroup` flows without experimental `Scenes Wizard`, and strict router order (`access`, `reentry`, `common`, `flow`, `settings`, `admin`, `fallback`) so `/reentry` is not swallowed by `common`'s `StateFilter(None)` catch-all while `/start`, `/menu`, `/cancel`, and `/help` always preempt FSM state and clear secrets in `finally`. First-time access passes inline captcha and `telegram_access_requests` with admin approval cards.

### `cli/`

`cli/main.py` (`COMMAND_DISPATCH` with 13 subcommands), `cli/wallet.py`, and `cli/telegram_users.py`. Every command opens SQLite via `async with Database`.

## 5. Minimal internal models

Core dataclass/Pydantic models (`domain/models.py`): `PositionKey` (distinguishes `LONG`/`SHORT` in HEDGE), `ProtectiveOrder`, `PositionState`, `AccountState`, `RiskPolicy`, `TargetPosition`, `TargetState`, `ExecutionAction`, `ExecutionPlan`, `TradingIdentity`, `SymbolFilters`, `QtyDecision`. Trading episodes `copy_trades` (`trade_id`, `direction = +/-1`) live in storage and link plans, journal rows, and `order_links`.

## 6. Planner and reconciliation

`Planner` (`trading/planner.py`) builds the minimal plan from `(actual, target)`.

- **Idempotency**: repeated `reconcile()` when `actual == target` emits 0 evaluated actions. Unevaluated generations report `-1`. Snapshot scope stays call-local via `ContextVar`. `degraded` clears only on a full authoritative report in `READY` across all followers with 0 failures, 0 actions, clean master, empty in-flight, ready leverage, and follower count within cap.
- **Rule 9 (protection convergence)**: each follower leg keeps at most one bot-owned Stop and one TP; duplicates (`extra_stops`/`extra_tps`) cancel via independent `CANCEL_ORDER` actions at priority 1, including on flat legs.
- **Rule 1 (DAG dependencies, bug #25)**: `SET_MARGIN_TYPE` -> `SET_LEVERAGE` -> `MARKET_OPEN` link through `action_id` and `depends_on_action_id`. Any predecessor failure or `UNKNOWN` marks dependent entries `BLOCKED`; closes and cancels stay independent.
- **Zero-target semantics**: `TargetPosition.hold_flat_until_episode_end=True` marks sticky dust-flat (`sync_basis.zero_target`, migration `12`) or external-close latch (`#60` to `#62`); `False` marks a transient flip-zero (old episode closes, new episode opens with opposite `direction`, migration `13`, clearing sticky markers).
- **External follower close**: an authoritative `non-zero` -> `flat` transition without a covering `CONFIRMED` `MARKET_CLOSE` (`executed_qty`, migration `61`) or `own_protective_filled` (`61`) latches an episode-bound block (`60`, upgrade quarantine `62`); details in [EXTERNAL_FOLLOWER_CLOSE_POLICY.md](EXTERNAL_FOLLOWER_CLOSE_POLICY.md).
- **Reconciliation triggers**: startup, master event, follower command completion, reconnect/boundary, periodic sweep (`reconcile_interval_s=15s`), and manual admin/CLI trigger.

## 7. Execution journal

Table `execution_commands`: `command_key` (PK), `account_id`, `trade_id`, `kind`, `payload`, `recovery_context`, `priority`, `status`, `attempts`, `last_error`, `client_order_id`, `operation_id`, `executed_qty`, `created_at`, `updated_at`.

Statuses (full CHECK): `PENDING`, `SENDING`, `SUBMITTED`, `CONFIRMED`, `UNKNOWN`, `FAILED`. Ephemeral `BLOCKED` is never persisted.

HTTP `502`/`503`/`504`, non-JSON `500` (`code == 0`), timeouts, and error codes `-1000`/`-1006`/`-1007` transition the command to `UNKNOWN`. Before transitioning a `MARKET` command from `PENDING` to `SENDING`, `recovery_context` is persisted (symbol, leg, pre-mutation Decimal position, expected signed delta). Runtime, retry, and boot share one resolver:

- `FOUND`: original COID reached a terminal state or `positionRisk` reflects the full expected delta;
- `PROVEN_NOT_EXECUTED`: COID is absent across three unsaturated `allOrders` reads and position did not move; only this outcome authorizes a fresh COID;
- `UNRESOLVED`: reads failed, `allOrders` saturated at 1000 rows, `recovery_context` is corrupt, or delta is contradictory; latches `degraded` and blocks new economic mutations while keeping reductions and protection open.

### Builder attribution (`builder + feeRate`)

Attribution is attached after `command_key` derivation when building `PlaceOrderRequest` (`builder`, `feeRate`, hard cap `0.001`). `BuilderAttributionProvider` returns `DIRECT`, `BUILDER_VALID`, or `BUILDER_UNAVAILABLE` from durable proof, active signer, strict tri-state Agent permissions (`read=True`, `perp=True`, `withdraw=False`), and config parity. On `UNAVAILABLE`, entries fail closed before HTTP while close/Stop/TP fall back without Builder fields. Only `-5026` invalidates attribution at runtime (entry fails closed; reduction gets one `DIRECT` retry).

## 8. Concurrency and scale (v1 launch cap: 10 followers)

Single asyncio process: distinct followers run concurrently (fan-out bounded by `DELTA_FANOUT_CONCURRENCY = 12` in `trading/coordinator.py`, delta coalescing owned by `DeltaDispatcher`), while mutations, nonces, and recovery for a single follower serialize on a per-account `asyncio.Lock`. All SQLite writes and atomic `INSERT ... RETURNING` nonce allocation serialize on `Database.write_lock` in explicit autocommit with immediate cursor closure. A shared `SlidingWindowLimiter` guards Aster's IP budget (`2,400 weight/min`).

## 9. Master and follower streams

Master `UserStream` is mandatory: socket receive starts before the post-connect callback, and disconnect cancels any slow post-connect callback. Each authoritative master boundary increments a process-local generation; events with `E <= cutoff` are dropped and mark affected symbols `dirty`. Queue overflow or envelope age `> 5s` closes admission and triggers coalesced REST recovery (at most 3 consecutive passes). `on_master_critical()` schedules boundary recovery asynchronously without blocking `ingest_loop()`.

Follower trading correctness relies strictly on REST confirmation and reconciliation. For Mini App live presentation, the process opens **on-demand** private `UserStream` connections only for REAL followers with active WS subscribers and closes them after an idle TTL (§20, zero weight for headless followers; SHADOW never opens sockets). Private stream events only trigger coalesced REST snapshots; after reconnect, `live` status publishes only after a successful REST boundary.

## 10. Stop / TP and Strategy Orders

Normalized state is independent of how the master placed protections (UI or conditional orders). Followers use standard `MARKET`, `STOP_MARKET`, `TAKE_PROFIT_MARKET` (plus limit `STOP`/`TAKE_PROFIT` when mirroring limit protections). Strategy OCO/OTOCO orders are intentionally excluded due to weight 50, complex recovery, and lack of a documented update WS event.

## 11. Core risk policies

- New follower entries require an observable master Stop;
- exceeding `max_entry_deviation` skips the entry (internal engine gate, not user-configurable);
- after an actual follower fill, risk recalculates against fill price; excess risk trims quantity while leaving master Stop price untouched;
- master Stop widening reduces follower quantity; Stop tightening never auto-scales up;
- `risk_percent` is the sole user-configurable risk parameter in Bot and Mini App.

## 12. Startup recovery

```text
BOOT -> migrate & 0700/0600 perms -> shadow-boot validation -> credentials & registry load
  -> clock-drift check (<= 2000ms) -> resolve_boot_unknowns (fail-closed on unresolved)
  -> mainnet preflight (mainnet only) -> position-mode bootstrap -> exchangeInfo filters
  -> master REST snapshot (rebuild_full) -> seed leverage catalog (best-effort, worker retries)
  -> startup follower reconcile (close/reduce/protect only) -> ingest + master WS + stream-ready wait (30s)
  -> post-connect master REST boundary -> close-only reconcile -> final master snapshot
  -> open process-local entry admission + entry reconcile -> READY
```

New entries open only when `READY`, master WS is alive, projector is clean, and `len(real_followers) <= max_followers`. `Stage2Process` (`application/engine.py`) boots `App`, `HistoryWorker` and user-event sweep, `MiniAppLiveRuntime`, Mini App aiohttp, `TelegramOutboxWorker`, and Telegram polling; shutdown reverses the order (close Telegram admission, stop user-event sweep, drain outbox, stop Mini App HTTP, stop `MiniAppLiveRuntime`, stop `HistoryWorker`, `App.stop()`, close Bot session).

Operational logging (`logging_utils.py`, `audit_log.py`): console + `RotatingFileHandler` (`data/logs/copytradeaster.log`, 10 MiB, 5 backups, `0600`). `_SecretSafeFormatter` redacts secrets across all record fields; `httpx`/`httpcore` log at `WARNING`. `log_onboarding_audit` records only `user_id`, opaque `account_id`, `mode`, `event`, `result`, `paused`, and typed classification without addresses, keys, or raw responses.

## 13. Minimal storage

SQLite table groups (`storage/migrations.py`, 66 migrations `0..65`):

- `accounts`, `credentials`, `copy_settings`, `agent_validations`, `builder_onboarding_attempts`;
- `master_events`, `copy_trades` (`direction = +/-1`, migration `13`), `order_links`, `execution_commands` (`recovery_context` `59`, `executed_qty` `61`), `sync_basis` (`zero_target` `12`, external-close latch `60`, `own_protective_filled` `61`, upgrade quarantine `62`), `app_state`, `nonce_store`;
- `telegram_users` (`access_enabled` revokes UI access without halting trading runtime), `telegram_access_requests`, `notification_outbox`;
- `follower_fills`, `follower_cash_flows`, `history_sync_state`, `follower_episode_*`, `history_scope_state`, `history_projection_boundaries`, `user_activity_events`, `user_event_delivery_state`.

Closed-trade PnL accounting: a single `net = gross + COMMISSION + FUNDING_FEE` figure publishes only under proven coverage; incomplete windows or non-USDT fees (`ASTER`) stay honest gross (`non_usdt_cost`). Builder fee policy (Builder fee settles inside `COMMISSION`) unlocks via environment-bound `accounts.builder_fee_policy` (migration `63`). Because the exchange timestamps `COMMISSION` 500 to 850 ms before the fill, `load_episode_money` bounds reads by the union of the episode span and matched cash-flow timestamps (`idx_follower_cash_trade`, migration `64`). History replay publishes only the position-mode book (`BOTH` or `LONG`/`SHORT`) matching the current authoritative boundary.

## 14. Failures and safety states

One follower's failure is isolated from all others. States: `SystemState` (`READY`, `STALE`, `DEGRADED`, `UNKNOWN`), `CopyState` (`ACTIVE`, `PAUSED`, `DEGRADED`, `BLOCKED`, `EMPTY`). `Pause` blocks new entries and growth (`allow_new_entries=false`) while keeping protection and closes active; `GLOBAL_EMERGENCY` is a separate confirmed admin action verified by two flat snapshots. Control-plane serialization uses per-account locks and a global mutation lock; global pause persists `false` first, then closes and drains `DeltaDispatcher` via `drain_and_fence()`.

## 15. Testing strategy

Test priority: pure unit (`risk/`, `planner/`), real WS payload replay (`tests/replay/`), `FakeAster` integration (`tests/integration/`), signed live Aster Testnet (`tests/testnet/`), and frontend Vitest (`miniapp/`). Core invariant: three consecutive steady-state `reconcile()` sweeps emit 0 commands (`test_reconciler_idempotent.py`). Details in [tests/AGENTS.md](../tests/AGENTS.md).

## 16. System contour composition

All contours share one core without changing architecture:

- **Trading core and CLI**: `domain`, `aster`, `master`, `risk`, `trading`, `storage`, `credentials`, `cli`;
- **Telegram control plane**: `application`, `onboarding` (`direct`), `notifications`, `telegram` (captcha + admin approval, inline UI, outbox);
- **Builder and Mini App**: `onboarding` (`builder`), `history`, `miniapp` (27 POST `/miniapp/api/*`, live WS, 4-tab SPA `miniapp/`, account-owned history, and `BuilderAttributionProvider`).

## 17. Filesystem tree

```text
copytradeaster/
├── pyproject.toml                  # Python 3.12 strict, uv.lock, ruff, pytest
├── AGENTS.md                       # root agent guardrails and context pointers
├── PRODUCT.md                      # product scope and UI principles
├── .agents/skills/                 # workspace runbook skills (testnet-verify, live-miniapp-verify)
├── miniapp/                        # Vite 8 + React 19 SPA (map: miniapp/AGENTS.md)
├── scripts/                        # operational scripts and doc gates (map: scripts/AGENTS.md)
├── docs/                           # living docs (index: docs/AGENTS.md)
├── src/copytradeaster/             # backend: app.py, config.py, logging_utils.py, audit_log.py,
│                                   # metrics.py + 15 packages (application, aster, bridge, cli, credentials,
│                                   # domain, history, master, miniapp, notifications, onboarding,
│                                   # risk, storage, telegram, trading)
├── tests/                          # unit/, integration/, replay/, testnet/, support/
└── data/                           # local SQLite DBs and logs (git-ignored, 0700/0600)
```

## 18. Architectural rules

1. Trading core never depends on Telegram or Mini App.
2. Raw Aster payloads normalize at the `aster/` and `master/` boundaries.
3. `risk/` does no I/O; `planner/` never calls Aster API; `executor/` never computes position size.
4. Financial write commands pass through the durable journal and `command_key`.
5. Reconciliation is a normal steady-state loop, not just emergency recovery.
6. One follower's failure is isolated from all others.
7. Introduce a new abstraction only with at least two real implementations or callers.
8. Keep one process and SQLite WAL until measured scale justifies extra infrastructure.

## 19. Where to place a new capability (Footprint Ladder)

Pick the first rung from the top that solves the task cleanly:

1. Extend an existing module without new boundaries or protocols.
2. Add a script under `scripts/` for a procedural operation.
3. Add a focused module inside an existing package (§4).
4. Add a new package `src/copytradeaster/<name>/` with an explicit protocol and update `docs/ARCHITECTURE.md` and `scripts/check_doc_facts.py` in the same commit.
5. Add a separate process or external DB only after measured load requires it (§1, §8).

## 20. Mini App live presentation

Live presentation runs in the same asyncio process across four boundaries:

1. process-local `FollowerSnapshotStore` holds the latest `AccountState`, UTC `captured_at`, and monotonic `revision`;
2. **on-demand** follower private streams open on the first active WS subscriber for an account and close after an idle TTL (zero weight for headless followers), triggering REST re-snapshots without mutating trading targets;
3. `MiniAppLiveHub` fans out only resource keys, `revision`, `epoch`, `captured_at`, and `health` over bounded latest-wins queues with immediate `4003` eviction (`evict_user`/`evict_account`);
4. `miniapp/src/live.ts` refetches DTOs with weak reads (`refresh=false`) and keeps last-good data visible during disconnects.

**WS protocol (`SEC-06`)**: `POST /miniapp/api/live-ticket` mints a single-use opaque ticket (max `8` per user), the client connects to `GET /miniapp/api/live` without `?ticket=` (`?ticket=` rejects `400`, foreign `Origin` rejects `403`), and sends first-frame `{"type":"auth","ticket":"..."}` (`5s` auth timeout, `max_msg_size=1024`, `5s` send timeout, caps `4/user` with `4009` eviction, `64` global, `16` pre-auth). Close codes: `4001` (auth fail/replay/timeout), `4003` (revoked/disconnected), `4009` (evicted by newer tab), `1008` (post-auth client frame).

**Freshness and liveness**: `hello` sets baseline `revision` and `epoch`; backend restart (`epoch` change) or `revision` gap triggers full live DTO revalidation. Server heartbeats every 10s; a visible WebView marks the channel silent after 30s, while hidden WebViews pause the deadline timer. One process-wide public mark-price stream (`live_quotes.py`) declares liveness on the first real price frame (not SUBSCRIBE-ack), tracks coverage **per symbol**, coalesces at `MARK_RENDER_CADENCE_S` (1s), and fills silent symbols via unsigned `GET /fapi/v3/premiumIndex` (weight 10, never mutates `captured_at`). `apply_mark_prices` skips flat rows (`qty == 0`, including empty HEDGE legs), and client `quoteStale` keeps quote re-reads weak without fencing in-flight reads.

**Live UX rules**: no manual refresh button exists. The top `LiveStatus` rail renders only when channel silence exceeds deadline (`Нет связи · N сек назад`); brief reconnects stay invisible. While the rail speaks, screens suppress duplicate transport banners (`railSpeaks`) without hiding mutation failures or empty states. `PullToRefresh` at scroll top is the sole manual refresh gesture (disables Telegram vertical swipe via Bot API 7.7+ `disableVerticalSwipes`/`enableVerticalSwipes`, triggers a strong read, and restores swipe). Brief internal fail-closed windows (periodic master boundary) stay hidden inside `ROUTINE_DEGRADED_GRACE_MS`; `useAgeSeconds` ticks verdict age locally; `SystemStatusScreen` re-checks stale Agent/Builder proof once on open. Public mark-stream preflight gate: `scripts/check_mark_stream.py`.
