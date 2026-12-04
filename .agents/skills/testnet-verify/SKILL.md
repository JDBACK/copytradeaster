---
name: testnet-verify
description: Run signed Aster Testnet E2E, SOLUSDT soak campaigns, expired agent renewal, and post-run FLAT-ALL cleanup. Use when executing CT_TESTNET=1 suites, testnet_soak.py, hybrid_load_test.py, or renewing expired Aster Testnet agents.
---

Runbook for signed Aster Futures V3 Testnet verification. Before starting, confirm `CT_ALLOW_MAINNET=false` and inspect [tests/AGENTS.md](../../../tests/AGENTS.md) and [scripts/AGENTS.md](../../../scripts/AGENTS.md) for current flags.

## Steps

1. **Preflight and isolation**:
   - Confirm `wallet.txt` (`0600`, literal keys `evm adress:`, `api wallet adress:`, `privte key:`) exists locally and is git-ignored.
   - Clone any needed SQLite state with `sqlite3.backup` (`0600`); keep `data/copytrade.sqlite3` untouched.
   - Run the unsigned mark-stream probe first:
     `uv run python scripts/check_mark_stream.py --network testnet --symbols SOLUSDT,ETHUSDT,BTCUSDT --seconds 15`
2. **Check agent expiry before running**:
   - Aster Testnet agents expire after ~30 days (`-1000 Agent expired` / `No agent found`).
   - If expired, renew via `delAgent` -> `approveAgent` (or fresh wallet + `faucet/claim`, retrying transient `099050`), swap encrypted DB credentials, and confirm signed `GET /fapi/v3/agent` returns `200`.
3. **Run signed suites and soak**:
   - Export `PYTHONPATH=.` when tests spawn subprocess helpers.
   - Signed suite: `CT_TESTNET=1 uv run pytest tests/testnet/ -v` (serialized by process-wide lock; never call `DELETE /fapi/v3/listenKey` while another bot uses the same account).
   - Multi-cycle soak targets `SOLUSDT` (Testnet `BTCUSDT` triggers `-4131 PERCENT_PRICE`):
     `CT_TESTNET=1 CT_SOAK=1 uv run python scripts/testnet_soak.py --symbol SOLUSDT --cycles 2 --max-followers 10`
4. **Restore and prove `FLAT-ALL` (completion criterion)**:
   - Run an independent signed REST audit (`positionRisk` + `openOrders`) across every touched account (`main`, `copyc1..3`, any provisioned `scale-f*` accounts) until **every account reports 0 open positions and 0 open orders**.
   - Restore any temporarily retargeted signer (e.g. `copyc2`), verify `.env` permissions (`0600`), delete temporary scratch DBs/logs, and confirm `git status` is clean.
   - Report exact pass/skip/fail counts with scope labels and update [docs/ENGINE_TEST_STATUS_2026-08.md](../../../docs/ENGINE_TEST_STATUS_2026-08.md) only if requested.
