# Scripts guidelines

Map of `scripts/`: operational launchers, testnet operators, load/soak runners, and offline checks. Read each script's safety gates before running. A local process or backup DB shares exchange accounts: `dev-up.sh` starts the configured bot, `preview_miniapp_engine.py` boots a real testnet engine on a backup copy, and `verify_menu_button.py --fix` writes Telegram Bot API state. Run Python scripts through `uv run python scripts/<name>.py`.

## Launch and preview

| Script | Purpose | Command |
|---|---|---|
| `dev-up.sh` | Full local stack: reuse-first live bot/tunnel check, `pnpm build` freshness, detached `cloudflared`, atomic `0600` `.env` update for `CT_MINIAPP_PUBLIC_URL`, detached `run-bot`, local `/miniapp/` wait, TLS-verified public edge check, and `verify_menu_button.py` convergence. Logs in `data/logs/`, PIDs in `data/*.pid`. | `./scripts/dev-up.sh` / `--rotate` / `stop` |
| `verify_menu_button.py` | Checks `getChatMenuButton` for default and all `CT_TELEGRAM_ADMIN_IDS` overrides against expected `/miniapp/` URL; `--fix` repairs via `setChatMenuButton`. Redacts bot token. | `uv run python scripts/verify_menu_button.py --expected-url <url> [--fix]` |
| `preview_miniapp_engine.py` | Point-in-time SQLite backup (`data/miniapp-preview.sqlite3`, `0600`, prod untouched, clears `CT_MINIAPP_PUBLIC_URL`), boots real testnet `App` + `MiniAppServer` with unsigned loopback dev session. | `uv run python scripts/preview_miniapp_engine.py --account <ID> --confirm-engine-preview [--port 8085]` |
| `audit_miniapp_browser.mjs` | Read-only Chromium CDP acceptance against a running bot (`smoke`, `swipe`, `series`, `nested`, `jitter`, `status`, `churn`, `shot`). Uses locally minted signed stub (`--init`, never commit). | `node scripts/audit_miniapp_browser.mjs smoke --init <stub.js>` |

## Manual testnet operators

| Script | Purpose | Command |
|---|---|---|
| `manual_master_order.py` | Manual master orders (`open`, `open-nostop`, `set-stop`, `move-stop`, `set-tp`, `move-tp`, `partial-close`, `close`) with fail-closed `is_testnet` guard. | `uv run python scripts/manual_master_order.py open SOLUSDT 0.5 2.0 long` |
| `capture_stream.py` | Records N seconds of master user-data WS into a replay JSON fixture. | `uv run python scripts/capture_stream.py 60 [outfile]` |
| `probe_builder_fee_source.py` | Signed testnet round trip (attributed vs `--no-builder` control) proving Builder fee settles inside `COMMISSION`; CLI twin `copytradeaster prove-builder-fee` writes the durable policy stamp. | `uv run python scripts/probe_builder_fee_source.py --section copyc2 [--no-builder]` |

## Load and soak campaigns (signed testnet)

| Script | Purpose | Command |
|---|---|---|
| `hybrid_load_test.py` | Hybrid REAL + SHADOW campaign over shared core on a cloned DB (`0600`, flat pre-check, cleanup in `finally`, healed-vs-unhealed journal audit). | `uv run python scripts/hybrid_load_test.py --symbol SOLUSDT --followers 30 --cycles 100 --max-followers 30` |
| `testnet_soak.py` | Multi-follower REAL testnet soak with forced listenKey reconnect, graceful restart, and real `SIGKILL` recovery. Requires both `CT_TESTNET=1` and `CT_SOAK=1`. | `CT_TESTNET=1 CT_SOAK=1 uv run python scripts/testnet_soak.py --symbol SOLUSDT --cycles 6 --max-followers 10` |
| `provision_scale_testnet.py` | Provisions 25 to 30 funded REAL testnet followers (`approveAgent` + `faucet/claim` + HEDGE normalization) into an isolated `0600` DB with zero `wallet*.txt` output. | `uv run python scripts/provision_scale_testnet.py --db data/scale-30real.sqlite3 --count 28` |
| `run_mainnet_pentagon_e2e.py` | Controlled Signal Bridge mainnet E2E harness (S0-S10) gated behind `CT_RUN_REAL_MAINNET_E2E=YES_REAL_MONEY`, `--confirm-real-mainnet`, tiny notional/equity caps, and flat pre/post assertions. Never run without explicit authorization. | `CT_RUN_REAL_MAINNET_E2E=YES_REAL_MONEY uv run python scripts/run_mainnet_pentagon_e2e.py --confirm-real-mainnet` |

## Repo and cluster checks (read-only)

| Script | Purpose | Command |
|---|---|---|
| `check_doc_links.py` | Validates relative `.md` links (and `#fragment` anchors with `--strict`) across all standing docs including `miniapp/README.md` and `.agents/skills/`. | `uv run python scripts/check_doc_links.py --strict` |
| `check_doc_budgets.py` | Compares mapped standing docs against line ceilings in `scripts/doc-budgets.json`. | `uv run python scripts/check_doc_budgets.py` |
| `check_doc_facts.py` | Static facts gate pinning routes, packages, migrations, CLI commands, tabs, architecture sections, visual assets, single-home counters, English-only prose, and code references. | `uv run python scripts/check_doc_facts.py` |
| `check_mark_stream.py` | Public unsigned mark-price stream gate (per-symbol coverage: exit 0 `STREAMING`, 3 `PARTIAL`, 1 `SILENT`, 2 error). | `uv run python scripts/check_mark_stream.py --network testnet --symbols SOLUSDT,ETHUSDT` |
| `benchmark_history.py` | Offline synthetic SQLite history capacity probe. | `uv run python scripts/benchmark_history.py` |
| `benchmark_episode_money.py` | Read-only DB backup cost probe for `load_episode_money` batch SQL calls and rows. | `uv run python scripts/benchmark_episode_money.py --account copyc1` |
| `verify_episode_money_bounds.py` | Proves bounded money scans match unbounded whole-history reads byte for byte. | `uv run python scripts/verify_episode_money_bounds.py --account copyc1` |

## Shared internal helpers (do not invoke directly)

`_common.py` (DB backup, testnet guards, signed client helpers), `_campaign_helpers.py` (shared soak/load cycle runner and journal audit), `_faucet_eip712.py` (testnet `ClaimTestnetToken` and `approveAgent` flow), `_mainnet_e2e_{guards,flatten,report,exchange,stack,s0,s1_s3,s4_s6,s7_s8,s9_s10}.py` (modular helpers for `run_mainnet_pentagon_e2e.py`), and `detach_process.py` (session-detached launcher for `dev-up.sh`).

## Operational gotchas

- **Tunnel DNS gate (`dev-up.sh`)**: `wait_tunnel_dns` waits for public DoH resolution before querying the local resolver. Querying the local resolver first caches NXDOMAIN for the zone's 1800s SOA minimum and breaks Telegram WebView with `ERR_NAME_NOT_RESOLVED`.
- **Expired testnet agent renewal**: Aster testnet agents expire after ~30 days (`-1000 Agent expired` / `No agent found`). Renew via `delAgent` then `approveAgent` for a fresh signer (or new wallet + `faucet/claim`, retrying transient `099050`), swap encrypted credentials in SQLite (`import-wallet --wipe` or replace `credentials`/`agent_validations`), and confirm signed `GET /fapi/v3/agent` returns 200 before booting `run-bot`.
