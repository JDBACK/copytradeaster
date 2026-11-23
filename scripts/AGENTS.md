# Scripts Guidelines

Map of `scripts/`: what each script does, how to run it, which gates apply.
Read each script's usage and gates before running. A local process or backup
DB does not isolate exchange accounts: `dev-up.sh` starts the configured bot,
and `preview_miniapp_engine.py` boots a real testnet engine using copied
credentials. `verify_menu_button.py` uses Telegram's API; `--fix` writes remote
configuration. `check_doc_links.py` is an offline repository check.
`benchmark_history.py` is an offline synthetic probe using temporary SQLite.
Use existing task authorization for live operations; a docs/UI edit alone
does not require starting the trading stack. `__pycache__/` is noise, ignore it.

## Launch and preview (local processes, live services)

| Script | Purpose | Run |
|---|---|---|
| `dev-up.sh` | Full local stack in one command: reuse-first (keeps a live bot/tunnel hostname on transient 502) → bundle freshness check (`pnpm build`) → detached `cloudflared` (PATH or `~/.t3/tools/cloudflared/*/linux-x64/cloudflared`) → portable `umask 077` atomic `.env` rewrite for `CT_MINIAPP_PUBLIC_URL` → detached `run-bot` → local `/miniapp/` (90×1s) → TLS-verified public edge wait via `edge_check` (no `-k`, DoH+`--resolve` fallback, 24×5s) → menu-button convergence wait (`verify_menu_button.py`, 24×30s). `stop` kills both; `--rotate` forces fresh URL. Logs in `data/logs/`, PIDs in `data/*.pid` | `./scripts/dev-up.sh` (reuse) / `./scripts/dev-up.sh --rotate` / `./scripts/dev-up.sh stop` |
| `detach_process.py` | Small stdlib launcher used by `dev-up.sh`: starts one command in a new session, redirects its output to a log, and records its PID so the bot/tunnel survive the terminal or Codex command that started them | internal helper; do not run directly |
| `verify_menu_button.py` | Bot-API convergence check for the Mini App menu button (stdlib only): `getChatMenuButton` for default + every `CT_TELEGRAM_ADMIN_IDS` per-chat override vs expected `.../miniapp/` URL; `--fix` rewrites mismatches via `setChatMenuButton` and re-confirms with retries. Token from `CT_TELEGRAM_BOT_TOKEN`/`.botkey`, redacted (`bot<token>`) in all output/errors. Exit 0 all match, 1 otherwise | `.venv/bin/python scripts/verify_menu_button.py --expected-url <url> [--fix]` |
| `preview_miniapp_engine.py` | Visual Mini App preview on the full engine: point-in-time copy of prod DB via SQLite backup API (`data/copytrade.sqlite3` → `data/miniapp-preview.sqlite3` `0600`, prod untouched, clears `CT_MINIAPP_PUBLIC_URL` for local dev mode) → boots a real `App` + `MiniAppServer` → unsigned loopback dev session (`PREVIEW_USER_ID=900_000_001`, bound to `--account`). Fail-closed: testnet URLs only | `python scripts/preview_miniapp_engine.py --account <ID> --confirm-engine-preview [--port 8085]` |
| `audit_miniapp_browser.mjs` | Real-Chromium acceptance over CDP (Node, no npm deps; auto-detects Linux `/usr/bin/chromium` & `/usr/bin/google-chrome-stable`) against the *running* bot: `smoke`, `swipe`, `series`, `nested`, `jitter`, `status`, `churn`, `shot`. Read-only: uses a locally minted signed `window.Telegram` stub (`--init`, never commit); blocks `telegram.org/js/telegram-web-app.js`; 15 s `Runtime.evaluate` bound | `node scripts/audit_miniapp_browser.mjs smoke\|swipe\|series\|nested\|jitter\|status\|churn\|shot --init <stub.js> [--seconds 190] [--tab 1] [--closed] [--after 95] [--out data/pull] [--url ...] [--chrome ...]` |

## Manual testnet operators (change exchange state)

| Script | Purpose | Run |
|---|---|---|
| `manual_master_order.py` | Manual master actions for reproducible smoke runs: `open` (qty/stop-pct/long-short), `open-nostop`, `set-stop`/`move-stop`, `set-tp`/`move-tp`, `partial-close PCT`, `close`. Fail-closed `is_testnet` guard, hedge legs (`leg_side`), `exchange_info` filters, ticker-price fallback | `python scripts/manual_master_order.py open BTCUSDT 0.002 0.5 [long\|short]` (full usage in the file docstring) |
| `capture_stream.py` | Records N seconds of the master user-data stream (`main` account from DB) into a replay fixture `{captured_at, count, events}`. Default target: `tests/replay/fixtures/captured_stream.json` | `python scripts/capture_stream.py SECONDS [outfile]` (default 60s) |
| `probe_builder_fee_source.py` (CLI twin: `copytradeaster prove-builder-fee --account <id> --yes`, testnet-only, writes the durable policy stamp used by the money layer) | Signed testnet round trip that locates the real Builder fee source: attributed (`builder`+`feeRate`) vs `--no-builder` control, matched by the order ids the exchange returned, three sources compared per `tradeId` (`userTrades.commission`, `income` `COMMISSION`, builder-side `fee`/`builderFee`). Prints the per-fill effective rate and a verdict, writes `data/builder-fee-probe.json` (`--report` overrides). Refuses non-testnet hosts, a non-flat account and an unapproved Builder; cancels/flattens in `finally`. The Builder-side `approvedUserList`/`userTrades` need an agent wallet that the Builder account does not have (`-1000 No agent found`), so approval is read from each follower's own signed `GET /fapi/v3/builder` | `uv run python scripts/probe_builder_fee_source.py --section copyc2 [--no-builder] [--qty 0.001] [--report data/x.json]` |

## Load/soak campaigns (signed testnet, artifacts in `data/`)

| Script | Purpose | Run |
|---|---|---|
| `hybrid_load_test.py` | Hybrid load: REAL signed-testnet master+followers plus SHADOW rows on `ShadowExchange`, shared coordinator/planner/executor/journal. Safety: refuses non-testnet REST URL, clones encrypted REAL creds preserving `algo` into a separate run DB (refuses if exists), requires flat/order-free accounts, cleanup in `finally`; supports `--symbol` (e.g. `SOLUSDT`), `%` SL/TP from live mark, bounded `-4131` master retry, `--max-followers`, healed-vs-unhealed journal audit | `--symbol SOLUSDT --followers 30 --cycles 100 --quantity 0.5 --stop-distance-pct 2.0 --timeout 60 --max-followers 30 --source-db/--run-db/--report`; evidence in `docs/reports/HYBRID_LOAD_TEST_REPORT_2026-08.md` |
| `testnet_soak.py` | Stage 1/3 REAL testnet soak: configurable `--symbol`/`--cycles`/`--timeout`/`--max-followers` + `%` SL/TP from live mark + forced listenKey reconnect + graceful restart + real SIGKILL recovery + healed-vs-unhealed journal audit. Reuses `hybrid_load_test` helpers | Gate: both `CT_TESTNET=1` and `CT_SOAK=1` (else `RuntimeError`); `--symbol SOLUSDT --duration 7200 --cycles 6 --timeout 120 --max-followers 30 --source-db/--run-db/--report` |
| `provision_scale_testnet.py` | Isolated 25–30 real funded testnet follower provisioner: clones master (preserving `AESGCM-v2` `algo`) into a fresh `0600` SQLite DB, runs 4-step `approveAgent` (+Builder) → `faucet/info` → `faucet/claim` (`ClaimTestnetToken`, domain `"Aster"`, chainId 56) → signed verify/HEDGE normalization, writes zero plaintext `wallet*.txt` | `uv run python scripts/provision_scale_testnet.py --target-db data/scale-30real.sqlite3 --count 28 [--concurrency 3] [--probe-fresh-position-risk]` |

## Repo checks (safe, local)

| Script | Purpose | Run |
|---|---|---|
| `check_doc_links.py` | Verifies every relative `.md` link in root/test/scripts/miniapp `AGENTS.md`, `PRODUCT.md`, `README.md`, `docs/**/*.md` resolves to an existing file (`--strict` also checks `#fragment` anchors). Run before docs commits per `docs/AGENTS.md` conventions | `python scripts/check_doc_links.py [--strict]` |
| `benchmark_history.py` | Offline synthetic capacity/commit probe over a temporary SQLite database; no Settings, credentials or network | `PYTHONPATH=src .venv/bin/python scripts/benchmark_history.py [--accounts N]` |
| `benchmark_episode_money.py` | Money-read cost probe on a real DB copy (read-only `sqlite3.backup`, live WAL never locked): per-episode `load_episode_money` plus the page batch the Mini App really issues, printing wall time, SQL calls and rows materialized per statement. This is what exposed the unbounded `follower_cash_flows` / income-window scans | `PYTHONPATH=src .venv/bin/python scripts/benchmark_episode_money.py [--source data/copytrade.sqlite3] [--account copyc1] [--limit 20]` |
| `verify_episode_money_bounds.py` | Proves the P4 bounds change no value: same episode read twice on one copy, bounds honoured vs stripped (`WholeHistoryRepository` reproduces the legacy full scan), diffing money/issues/proof with a mismatch counter and both timings | `PYTHONPATH=src .venv/bin/python scripts/verify_episode_money_bounds.py [--source ...] [--account copyc1] [--limit 20]` |
| `check_doc_budgets.py` | Offline line-budget gate for agent maps: compares each file against `doc-budgets.json`, exit 1 on excess | `python scripts/check_doc_budgets.py` |
| `check_doc_facts.py` | Offline facts-gate for standing docs: pins Mini App route / package / screenshot / asset / section counts and claim-vs-truth consistency (probes P-POST…P-SECTIONS); hot suite counters print SKIPPED, suites never run | `python scripts/check_doc_facts.py` |

## Cluster probes (public reads, no credentials)

| Script | Purpose | Run |
|---|---|---|
| `check_mark_stream.py` | Pre-mainnet gate for the public mark-price stream: reads the official WS (`subscribe` path, then `raw` for a single symbol) and the unsigned `premiumIndex` fallback, prints per-symbol frame counts/gaps and one verdict, with a frame reader independent of `miniapp/live.py`. The verdict is per symbol, so one healthy symbol cannot pass for a silent sibling: exit 0 `STREAMING` only when every requested symbol delivered frames, 3 `PARTIAL` when only some did, 1 acknowledged-but-silent, 2 probe failure. Needs no `.env`, database or keys. Measured 2026-09-10: mainnet STREAMING (~1 s gaps), testnet SILENT → REST fallback carries presentation quotes there | `.venv/bin/python scripts/check_mark_stream.py [--network testnet\|mainnet] [--symbols BTCUSDT,ETHUSDT] [--seconds 30]` |

## Conventions

- The venv is `uv`-managed: `uv sync` provisions interpreter + deps and `uv run <tool>` is the canonical invocation. Rows below keep `.venv/bin/python ...` — the interpreter still lives at that path, so both forms work.
- Exchange-touching scripts go through `Settings()` + `Database` + `SqliteCredentials` — secrets only from env/DB, never from argv. `src/` reachability is via `sys.path` insert (`capture_stream`, `manual_master_order`, `benchmark_history`) or the environment (`hybrid_load_test`, `testnet_soak`, `preview_miniapp_engine`); stdlib-only checks (`check_doc_links`, `detach_process`, `verify_menu_button`) and the offline `benchmark_history` probe (temporary SQLite, `Database` only) use neither.
- Campaigns write JSON reports (`--report`) and never touch prod DB directly: clone it (hybrid/soak) or backup-API-copy it (preview).
- New ops scripts go here with usage in the docstring (`Usage:`/`Commands:`/`Run:` block); visual previews follow `preview_miniapp_engine.py` (backup copy + dev user + `--confirm-*` flag).

**Tunnel hostname DNS gate (dev-up.sh):** after starting cloudflared, `wait_tunnel_dns`
waits (a) for the new hostname in public DoH and only then (b) for this machine's own
resolver. Asking the local resolver first makes macOS cache the NXDOMAIN for the zone's
1800s SOA minimum, and Telegram WebView then fails with ERR_NAME_NOT_RESOLVED for ~30
minutes although the tunnel and edge are healthy; the only recovery is `--rotate`, which
invalidates the Telegram menu button for minutes. The reuse path applies the same check and
fails loudly instead of serving READY on a locally unresolvable hostname.
