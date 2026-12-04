# Pre-Mainnet Audit, Refactor, Hardening, and Live E2E Campaign (2026-11)

- **Campaign date**: `2026-11-23` (Bend evaluation updated `2026-12-04`)
- **Commit range**: `67acb50` to `1e0316b` (`main`, Phase 2 Waves 1 and 2, `phase3-fix1..fix5`, Phase 4 docs)
- **Network**: Aster Futures V3 **Testnet ONLY** (`CT_ALLOW_MAINNET=false` preserved; this campaign does not enable mainnet trading)
- **Related docs**: single home for current suite counters [ENGINE_TEST_STATUS_2026-08.md](../ENGINE_TEST_STATUS_2026-08.md), architecture [ARCHITECTURE.md](../ARCHITECTURE.md), doc map [AGENTS.md](../AGENTS.md).

## 1. Phase 1: Codebase audit and Bend evaluation

Five independent audit slices identified 18 security items (`SEC-01` to `SEC-18`), 14 functional and API defects (`B1` to `B8`, `P0-TG-FSM`, `P0-NET-PNL`, `P0-FE-HELLO`, `P0-FE-LOCK`, `P1-LIVE-FALLBACK`, `P1-FE-CONTRACT`, `P1-NOTIF-DB`), 6 scaling bottlenecks (`S1` to `S6`), and 17 oversized modules.

### Bend verdict: stay on Python 3.12 (`REMOVE_STALE_BEND_REFS`)

The original November report cited Bend 1 24-bit numbers (`u24`/`f24`), which became outdated. Empirical re-evaluation of Bend `2.0.40` (`BendTT`, December 2026) confirmed:

- `Base` in Bend `2.0.40` provides only `Nat`, `U32`, and `F32` (no `Decimal`, `U64`, `I64`, TLS/SQLite/crypto, or Python FFI), so financial execution stays on Python 3.12 with `_DecimalStrict`.
- A 12-law formal proof prototype passed `bend PROOF.bend --verdict` in `256.8 ms` (median) and failed all 4 negative tests closed, but verifies a standalone `.bend` model rather than `src/copytradeaster/`.
- Pure Python kernels already run in `2.75 us` (`entry_quantity`) and `26.34 us` (`build_plan`), while the system bottleneck is network I/O and Aster's `2,400 weight/min` limit.
- Decision: remove stale Bend references from `AGENTS.md` and keep Python 3.12 + `pytest` as the sole runtime and verification stack (optional formal proofs are justified later only alongside a mandatory differential `pytest` oracle).

## 2. Phase 2: Security, defects, scaling, and decomposition

### 2.1 Security (`SEC-01` to `SEC-18`)

- `SEC-01`: `_SecretSafeFormatter` redacts message, `exc_text`, and `stack_info` (`ws/<listenKey>`, `bot<id>:<token>`, 130-hex signatures, 64-hex keys, `initData`, `ticket`, `hash`).
- `SEC-02`: `access_enabled` is the sole interactive access boundary; added `evict_user`/`evict_account` (WS close `4003`), `AND access_enabled=1` outbox filter, and atomic `telegram-user block`.
- `SEC-03`: `AsterNetworkProfile.aster_chain` threaded through onboarding, management API, and CLI; UI environment badge reads `session.environment`; `manual_master_order.py` restricted to testnet.
- `SEC-04`: fail-closed `CT_MINIAPP_DEV_UNSIGNED`, loopback-only with no proxy headers, `hmac.compare_digest`, `vite build` refuses `VITE_DEV_USER_ID`.
- `SEC-05`: unified security middleware (including `HTTPException` and 404) sets CSP `frame-ancestors`, HSTS (HTTPS), `nosniff`, `no-referrer`, `Permissions-Policy`, `CORP: same-origin`, and `Cache-Control: no-store` on `/miniapp/api/*`.
- `SEC-06`: `/miniapp/api/live` WS hardening: caps `4/user` (`4009`), `64` global, `16` pre-auth, `8` tickets/user, `Origin` check (`403`), `max_msg_size=1024`, post-auth client frame closes `1008`, first-frame auth `{"type":"auth","ticket":"..."}` (`?ticket=` returns `400`).
- `SEC-07`: auth on `POST /miniapp/api/client-log`, multi-tier HTTP rate limiting (`refresh_cooldown_s=5.0`), TTL-bounded in-memory stores.
- `SEC-08`: `AESGCM-v2` with AAD binding for `credentials` and `builder_onboarding_attempts` (`AESGCM-v1` read fallback retained).
- `SEC-09`: client WYSIWYS validator `validateApproveAgentTypedData` (chainId 56, no withdraw/spot, `MaxFeeRate <= 0.001`) and server `PREPARED` invalidation on config drift.
- `SEC-10` to `SEC-18`: `0700`/`0600` perms on DB and `-wal`/`-shm`, mainnet preflight blocking loose perms and `wallet*.txt`, removed `curl -sk` and macOS-only `sed` in `dev-up.sh`, strict `initData` parsing, `miniapp_init_data_ttl_s <= 3600` on mainnet, `0.001` cap in `approve_builder`, testnet-only direct onboarding, dotfile `404`, `Host` allowlist, parameterized `LIMIT ?`, SQL identifier allowlist, and `RLIMIT_CORE=(0, 0)`.

### 2.2 Functional fixes and scale (`B1` to `B8`, `S1` to `S6`)

- `B1` to `B8`: fixed `HistorySynchronizer._next_window` hiatus gap, camelCase fields in `sign_registration`/`approve_builder`, per-`PosSide` `validate_resume_safety`, `Database` async context manager, unbounded span preservation on mixed open+closed batches, `-4131 PERCENT_PRICE` outside `UNKNOWN_CODES`, `UNKNOWN` handling for `SET_LEVERAGE`/`CANCEL_ORDER` timeouts, dual DAG dependency checks, and `dry_run` before burning nonce.
- `P0-TG-FSM`, `P0-NET-PNL`, `P0-FE-HELLO`, `P0-FE-LOCK`, `P1-LIVE-FALLBACK`, `P1-FE-CONTRACT`, `P1-NOTIF-DB`: FSM reset on exit commands, isolated global-flatten button, single net PnL with honest `non_usdt_cost` fallback, eliminated cold `revisionGap` storm and `pullRefresh` self-lock, split 5s stream vs 12s fallback in `live_quotes.py`, 17 UI error codes, eliminated redundant `recover_expired()` writes.
- `S1` to `S6`: scoped `openOrders` after `positionRisk` (50w down to 11-14w), snapshot copy under `_state_lock`, delta coalescing in `DeltaDispatcher` (`drain_and_fence`) and `DELTA_FANOUT_CONCURRENCY = 12` semaphore in `coordinator.py`, `signer_address` cache, FIFO `SlidingWindowLimiter`, `httpx.Limits(150/64)`, on-demand follower private `UserStream` only for active WS subscribers, `PRAGMA synchronous=FULL`, and `PRAGMA data_version` `sync_basis` cache invalidation.
- Decomposed 17 oversized modules (`application/service.py`, `storage/repositories.py`, `trading/coordinator.py`, `trading/executor.py`, `app.py`, `telegram/menu/`, `miniapp/server.py`, `RiskRuler.tsx`, `AppShell.tsx`, etc.).

## 3. Phase 3: Defects discovered live on Aster Testnet (`phase3-fix1..fix5`)

| Wave | Commit | Production defects fixed |
|---|---|---|
| `phase3-fix1` | `9f911ed` | EIP-712 field order and `builderName` in `approve_builder()`; `RiskPolicy`/`agent_validations` in `provision_scale_testnet.py`; observer in `testnet_soak.py`. |
| `phase3-fix2` | `f84ad74` | `ContextVar` `CT_FOLLOWER_SNAPSHOT_SYMBOLS` clobbering in `Coordinator.recompute_follower` (cut boot weight from 4,500 to baseline); single `master_fresh` evaluation in `Reconciler.reconcile`; stop-before-cleanup order in soak; first `resume()` with empty `agent_validations`. |
| `phase3-fix3` | `92171e1` | `ACCOUNT_UPDATE` arriving 7 ms before `ORDER_TRADE_UPDATE(x=TRADE)` isolated in `MasterProjector._au_drift` with self-heal in `_apply_fill`; async `on_master_critical()` dropped `ingest_age_s.max` from `121.65s` to `0.026s`. |
| `phase3-fix4` | `56d32d5` | `TargetPosition.preserve_master_ref` (excluded from `canonical_target()`) stopped clobbering `sync_basis.master_ref_abs` on suppressed growth. |
| `phase3-fix5` | `1b1f59d` | Skipping flat HEDGE rows (`qty == 0`) in `apply_mark_prices()` plus `quoteStale` eliminated 1/s spam and cold `429`s; `HistoryWorker` priority (`fills` 0, `income` 1, `capture` 2) and per-episode `income_complete`; `.btn-ghost` CSS; notice dedup in `views_user.py`; active-lock wait in `_has_unsettled()`. |

## 4. Phase 3: Live Aster Testnet evidence

- **API probes and 30 REAL followers**: untouched wallets return 1 flat row per symbol (fail-closed `rows == []` confirmed); `approve_builder` returned `200` and verified via `GET /fapi/v3/builder`; `provision_scale_testnet.py` provisioned 30 REAL accounts (`0` errors, `0600` DB).
- **30-REAL-follower `SOLUSDT` soak (`soak5`, `56d32d5`)**: 5 full 7-phase cycles (~60 min), journal `1,978 / 1,978 CONFIRMED`, `0` errors, `request_weight_per_min = 2,106 / 2,400`, `ingest_dropped_total = 0`.
- **10-REAL-follower fault-injection soak (`56d32d5`, launch cap 10)**: exit `0`, `252 / 252 CONFIRMED`, passed `forced-reconnect`, `graceful-restart`, and real `SIGKILL` (`return_code=-9`), `11/11 FLAT-ALL`.
- **`HistoryWorker` and live checks**: `0` warnings/deadlocks, `net_complete` on USDT (`copyc2`) and honest `gross_only` (`non_usdt_cost`) on ASTER; `check_mark_stream.py` exited `0 STREAMING`; local and tunnel HTTP/WS security probes 100% PASS; Chromium CDP 8/8 modes PASS; Chrome Telegram WebView + Bot E2E 4/4 re-verification PASS on `1b1f59d` (live `SOLUSDT` close card delivered `Итог сделки: -0,19411755 USDT` with 8-decimal parity in Mini App).
- **Stage 3E independent signed REST audit (`1b1f59d`)**: QA stack stopped, `.env` restored (`0600`), prod DB `data/copytrade.sqlite3` untouched, `34 / 34` unique REAL Testnet accounts `FLAT-ALL` (`0` positions, `0` open orders).

## 5. Residual observations and verdict

1. `R2` (P2): after multi-week downtime (<90d), `capture` walks back in +7d steps with intermediate backoff until caught up.
2. `DEF-3D-05` (P3): `Обновлено в HH:MM UTC` on the bot home card does not always refresh instantly after `Статус`, an admin with a linked follower sees a couple of skip cards in the ~1s pre-stop window, and `Trade Detail` uses typographic minus in the header vs ASCII minus in breakdown rows.
3. Testnet `BTCUSDT` book remains thin (`-4131 PERCENT_PRICE`); live soaks target `SOLUSDT`.
4. Local `wallet.txt` (`0600`) is Testnet-only; `_mainnet_preflight` fails closed if any `wallet*.txt` exists on mainnet.

Current automated suite counters and live verification status live solely in [docs/ENGINE_TEST_STATUS_2026-08.md](../ENGINE_TEST_STATUS_2026-08.md). Verdict: pre-mainnet hardening and live Testnet E2E are complete with fail-closed `CT_ALLOW_MAINNET=false` intact.
