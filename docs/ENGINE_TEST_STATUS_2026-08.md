# CopyTradeAster Test Status and Bug Registry

Single source of truth for current suite pass counts, live acceptance status, and closed defects. Never duplicate these counters in other docs. Historical August and September 2026 campaign journals remain in git history.

## Current verification gates

| Gate | Command | Baseline `1e0316b` (2026-11-23) | Simplified tree `032391c` / `1d951f1` (2026-12-04) |
|---|---|---|---|
| Backend offline suite | `uv run pytest -q -m "not testnet"` | 1789 passed, 2 skipped, 96 deselected | 1831 passed, 2 skipped, 96 deselected (0 failed, 87.87s on `1d951f1`) |
| Backend coverage | `uv run pytest -q -m "not testnet" --cov=src/copytradeaster` | 88% (documentary floor >= 87%) | 92% (18069 stmts, 1520 missed, 31 files at 100%) |
| Shadow scale preflight | `CT_LOAD=1 uv run pytest tests/integration/test_shadow_scale.py` | 2 passed (30x100, 100x20) | 2 passed in 67.19s (30x100, 100x20; total 1833 passed) |
| Python lint & format | `uv run ruff check --extend-select RUF100 . && uv run ruff format --check .` | 0 errors (401 files) | 0 errors, 0 `# noqa`/`# type: ignore`, 100% formatted |
| Mini App tests | `cd miniapp && pnpm test` | 37 files / 437 passed | 37 files / 395 passed (0 failed, fixture consolidation) |
| Mini App lint & build | `cd miniapp && pnpm lint && pnpm build` | Oxlint 0/0, 0 `.map` files | Oxlint 0/0 (105 files), Vite build PASS, 0 `.map` files |
| Doc gates | `check_doc_links --strict`, `check_doc_budgets`, `check_doc_facts` | all PASS | all PASS (links, `8/8` budgets, `15/15` probes incl. `P-LANG`) |

## Bend 2.0.40 evaluation (2026-12-04)

Empirical re-evaluation of Bend `2.0.40` (`BendTT`, commit `624dd9f4`) replaced the outdated November Bend 1 (`u24`/`f24`) rationale:

- `Base` in Bend `2.0.40` exposes only `Nat`, `U32`, and `F32` (no `Decimal`, `U64`, `I64`, or Python FFI).
- A 12-law prototype passed `bend PROOF.bend --verdict` in `256.8 ms` median and failed all 4 negative tests closed, but proves properties of a standalone `.bend` model rather than Python production code.
- Verdict: `REMOVE_STALE_BEND_REFS`. Stale Bend references were removed from `AGENTS.md`; Python 3.12 with `_DecimalStrict` and `pytest` remains the sole runtime and verification stack.

## Live Aster Testnet E2E acceptance of simplified tree (`032391c`, 2026-12-04)

Full simplification breakdown, module migration map, and all 20 closed pre-mainnet defects (`BUG-01..04`, `GEM-07`, `F1A/B`, `F2A/B`, `SCR-01..04`, `NOTIF-01/02`, `ONB-01`, `APP-01`, `SEC-11`, `TST-01`, `OPUS-01..03`): [SIMPLIFICATION_ALMANAC.md](SIMPLIFICATION_ALMANAC.md).

- **Mark stream and signed Testnet pytest (Wave 7B)**: `check_mark_stream.py` exited `0 STREAMING` (`39` frames in `15s`: `BTCUSDT=13`, `ETHUSDT=13`, `SOLUSDT=13`, cadence `1.00s`, REST fallback `794 ms`). All 32 `tests/testnet/` files (96 tests) ran sequentially: `74 passed, 8 skipped, 14 failed` with **0 production code regressions** (all 14 failures confirmed as pre-existing Testnet book/balance/static-`wallet.txt`/FK-cleanup quirks from `main`; 2 test-helper refactor defects fixed in `ba57c3d` and re-verified live).
- **10-follower REAL `SOLUSDT` live soak and `FLAT-ALL` audit (Wave 7B)**: provisioned 10 fresh REAL accounts (`scale-f01..10`, `0` errors); 2 full 7-phase `testnet_soak.py` cycles exited `0` (`512.57s`), **`276 / 276 CONFIRMED`** (`0` in-flight, `0` failures, `ingest_dropped=0`, `weight 2,149 / 2,400`), passing 3/3 fault injections (`forced-reconnect`, `graceful-restart`, `SIGKILL -9` with stale-heartbeat proof). Independent signed REST audit: **`15 / 15` accounts `FLAT-ALL`** (`DIRTY_TOTAL: 0`).
- **Live Mini App, security, Chromium CDP, and Telegram (Wave 7C)**: live `run-bot` reached `READY master_generation=3` (0-command reconcile invariant), `verify_menu_button.py` exited `0`; **10/10** live HTTP/WS security probes PASS; **8/8** Chromium CDP modes (`audit_miniapp_browser.mjs`) PASS (`churn` confirmed `liveSockets=1`, 0 manual refresh buttons, `jitter` 0 warnings); live Chrome `browse` (4 tabs, 20 closed trades, `#070707`, `.btn-ghost`, 0 console/page/429 errors) and silent Telegram `/menu` (`<1s` reply, 0 bot errors, idempotent `dev-up.sh stop`).
- **Prior 30-REAL baseline (`1e0316b`, 2026-11-23)**: [reports/PRE_MAINNET_AUDIT_REFACTOR_E2E_2026-11.md](reports/PRE_MAINNET_AUDIT_REFACTOR_E2E_2026-11.md) (60-min 30-REAL soak `1,978 / 1,978 CONFIRMED`, `34 / 34 FLAT-ALL`, live close card `-0,19411755 USDT`).
- **Mainnet status**: `CT_ALLOW_MAINNET=false` remains enforced; enabling real funds requires explicit owner sign-off.

## Downstream `pentagon-boost` Signal Bridge & Deposit Share 1:1 status

- **Capabilities on top of `main`**: authenticated Signal Bridge HTTP receiver (`bridge/{protocol,source,server,aliases,heartbeat,projection,runtime}.py`), 1:1 `Deposit Share` sizing (`risk/engine.py`, `trading/target_deposit_share*.py`), post-open `ADJUST_MARGIN` parity and liquidation warning (`trading/coordinator_margin.py`), EX-1 isolated-margin reduce floor cushion and EX-2 read-only GET retries, dynamic symbols (`"*"`), scrolled-viewport freeze, migration `65` (`reentry_prompts` + `sync_basis` reentry columns), `Re-Entry Prompt` (`/reentry`) and bounded auto-reentry (`trading/coordinator_reentry.py`).
- **Post-sync verification on `feat/full-180h-campaign` (synced from `main` `be13b64`, 2026-12-04)**:
  - **Backend suite**: `CT_MASTER_SOURCE=aster_ws CT_ALLOW_DYNAMIC_SYMBOLS=false uv run pytest -q -m "not testnet"` -> **`1999 passed, 2 skipped, 97 deselected` (`95.75s`, `0` failed)**.
  - **Shadow scale preflight (`CT_LOAD=1`)**: `tests/integration/test_shadow_scale.py` -> **`2 passed` (`93.70s`, `30x100` and `100x20`)**.
  - **Lint, LOC & doc gates**: `ruff check --extend-select RUF100 .` and `ruff format --check .` PASS (`0` errors, `0` `# noqa`/`# type: ignore` in `src/`); every prod file `<= 400 LOC` (`src/` max `399`, `scripts/` max `396`, `miniapp/src/` max `394`); `check_doc_links --strict` (`16` files), `check_doc_budgets` (`8/8`), `check_doc_facts` (`15/15` incl. `P-LANG`) PASS.
  - **Mini App**: `oxlint` `0/0` (`105` files), Vitest **`37 files / 395 passed`**, `vite build` PASS (`0` `.map` files).
  - **Independent adversarial reviewer**: `22/22` `main` pre-mainnet fixes verified intact at `file:line`, `100%` Signal Bridge v1 wire parity with `pentagonstream`, `0` P0/P1/P2 findings (`APPROVE_FOR_LIVE_E2E`).
  - **Mark stream (Testnet)**: `check_mark_stream.py --network testnet --symbols SOLUSDT,ETHUSDT,BTCUSDT --seconds 15` -> exit `0 STREAMING` (`42` frames: `BTCUSDT=14`, `ETHUSDT=14`, `SOLUSDT=14`, `1.00s` cadence, `699 ms` REST fallback).
  - **Live cross-repo AsterDex Testnet E2E (`S1–S9`)**: `CT_TESTNET=1 uv run pytest tests/testnet/test_pentagon_bridge_live_e2e.py -v -s` -> **`1 passed in 211.55s` (`51 CONFIRMED` real Testnet commands on isolated `pbe-f01`, `CT_ALLOW_MAINNET=false`, ephemeral loopback bridge, `0` unresolved commands, independent post-shutdown signed REST `FLAT-ALL` verified)** covering S1 naked 1:1 open (`0.019 == 0.019`), S2 TP/SL replace-before-cancel, S3 scale-in + `+49.06 USDT` `isolatedWallet` top-up + partial close, S4 simultaneous HEDGE + dynamic `CLUSDT` `2x` clamp, S5 scrolled-viewport freeze + `ETHUSDT` open, S6 manual external-close latch (`0` prompts), S7 own-SL fill -> `REENTRY_PROMPT` -> confirm live re-entry (`0.014`), S8 stale-heartbeat close-only + new-epoch resync guard + real 54h Boost slice (`-0.100` @ `50x` + TP + flat), and S9 mid-profit HEDGE 1:1 lock (`+0.100`/`-0.100` @ `50x`, `long_liq 48815.45 < long_sl 49514.00`, `short_liq 52332.84 > short_sl 51876.70`, `0` steady commands).

## Closed bug registry (`#1` to `#27` and Phase 2/3)

| # | Defect | Root cause and pinned invariant |
|---|---|---|
| 1 | Target oscillation during sweep | Master magnitude tracker updates on every `recompute`, not only WS deltas. |
| 2 | SQLite `database is locked` | Autocommit, immediate cursor close, `Database.write_lock`, atomic `INSERT ... RETURNING` nonce. |
| 3 | Imported accounts silently skipped | `import-wallet` seeds a default `copy_settings` policy. |
| 4 | Scale-back-up after partial close | `STALE_MASTER` guard (<5s) blocks sizing on stale master state. |
| 5 | Followers missed TP | Target propagates master `tp_price` into `Planner`. |
| 6 | Phantom position reopen | Fill side derives solely from `S`; `ACCOUNT_UPDATE` is informational, never a mutator. |
| 7 | Skipped `qty` assignment | Protection slot cleanup executes inline without early return. |
| 8 | Re-entry after own TP fill | `OWN_PROTECTIVE_FILLED` covers both Stop and TP for the active episode. |
| 9 | Limit `STOP`/`TAKE_PROFIT` ignored | Projector and slots handle both `*_MARKET` and limit flavors. |
| 10 | Limit protections rejected `-1102` | `Planner` computes required `price = trigger +/- 0.05%`. |
| 11 | `-4014 Price not increased by tick size` | Align prices by dividing by `tickSize`, never `quantize`. |
| 12 | Stale duplicate protection after failed cancel | Snapshots report `extra_stops`/`extra_tps`; Planner Rule 9 cancels them at priority 1. |
| 13 | Failed `CANCEL`/`SET_LEVERAGE` non-retryable | Existing `FAILED` row transitions back to `PENDING` under its original `command_key`. |
| 14 | Reopen after dust reduction to zero | `sync_basis.zero_target` (migration `12`) persists intentional dust-flat until next episode. |
| 15 | Fix #14 broke ONE_WAY flip | `TargetPosition.hold_flat_until_episode_end` separates sticky dust-zero from transient flip-zero. |
| 16 | Flip failed to open new episode | Sign flip closes prior `copy_trades` and opens a new row with `direction = +/-1` (migration `13`). |
| 17 | Fixed Stop/TP under-covered position growth | `ProtectiveOrder.orig_qty`, `closePosition=true` for market protections, qty-aware replacement. |
| 18 | Repeat emergency swallowed by old `CONFIRMED` | Persistent UUID `operation_id`, pause before snapshots, two flat verification snapshots. |
| 19 | Boot reached `READY` with unresolved `UNKNOWN` | `resolve_boot_unknowns` resolves all in-flight rows; `UNRESOLVED` blocks `READY`. |
| 20 | `READY` survived `SIGKILL` | Runtime UUID plus heartbeat; stale heartbeat reports `stale`. |
| 21 | `FakeAster`/`ShadowExchange` hid protection errors | Enforced strict ONE_WAY/HEDGE, `closePosition`, and partial-fill rules. |
| 22 | Direct onboarding hid preflight cause | Typed `OnboardingApplicationError.code` and safe UI enum mapping. |
| 23 | Stacked onboarding cards in Telegram | Delete user input before validation, fresh cards, and retired anchor cleanup in FSM. |
| 24 | Raw command names in Telegram alerts | Unified formatter in `notifications/formatter.py` and `trade_cards.format_user_event`. |
| 25 | `FAILED` `SET_LEVERAGE` did not block `MARKET_OPEN` | DAG `action_id`/`depends_on_action_id` marks dependent entries `BLOCKED`. |
| 26 | Known leverage lost on flat symbol | `AccountState.symbol_leverages` reads all `positionRisk` rows, including flat. |
| 27 | False liquidation guard on HEDGE (25.5M) | Liquidation side checked against current mark (wrong-side guard). |
| P2 | `SEC-01..18`, `B1..B8`, `P0-*`, `S1..S6` | Closed in Phase 2 (`PRE_MAINNET_AUDIT_REFACTOR_E2E_2026-11.md` §2). |
| P3 | `phase3-fix1..fix5` | Closed after live 30-REAL soaks and Chrome WebView checks (`PRE_MAINNET_AUDIT_REFACTOR_E2E_2026-11.md` §3). |
| S1 | 20 simplification & Opus pre-mainnet fixes (`BUG-01..04`, `GEM-07`, `F1A/B`, `F2A/B`, `ONB-01`, `APP-01`, `SEC-11`, `OPUS-01..03`, etc.) | Closed before `032391c` ([SIMPLIFICATION_ALMANAC.md](SIMPLIFICATION_ALMANAC.md) §4.2). |

## Deliberate boundaries and open non-blocking items

1. **Follower entries are always `MARKET`**: master limit orders copy upon execution (`fill-copy`).
2. **Single runtime process**: heartbeat detects crash/staleness but is not a distributed mutex preventing two `App` processes on one SQLite DB.
3. **Matching position mode**: operator keeps master and follower modes aligned (ONE_WAY or HEDGE); Multi-Assets never toggles automatically.
4. **Non-USDT fees (ASTER)**: without historical FX rates, affected trades stay honest `gross_only` (`non_usdt_cost`); valuation policy remains open.
5. **P2 proof gap**: full `App`/OS-process restart across external-close latch (`#60` to `#62`) is verified via `Coordinator`/`Executor` rebuild on shared SQLite, not full OS respawn.
6. **Non-blocking Phase 3 observations**: `R2` (multi-week `capture` backfill stepping +7d), `DEF-3D-05` (minor UI cosmetics), and thin Aster Testnet `BTCUSDT` book (soak campaigns use `SOLUSDT`).
