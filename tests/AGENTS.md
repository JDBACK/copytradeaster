# Tests guidelines

Map of `tests/`: suite structure, shared support modules, isolation rules, and signed Aster Testnet protocol. Current suite counters live exclusively in [docs/ENGINE_TEST_STATUS_2026-08.md](../docs/ENGINE_TEST_STATUS_2026-08.md) and are never duplicated here.

## Suites and commands

```bash
uv run pytest -q -m "not testnet"                          # offline suite (unit + integration + replay)
uv run pytest -q -m "not testnet" --cov=src/copytradeaster # coverage check (documentary >= 87%)
CT_TESTNET=1 uv run pytest tests/testnet/ -v               # signed live Aster Testnet (wallet.txt required)
CT_LOAD=1 uv run pytest tests/integration/test_shadow_scale.py # 30x100 + 100x20 shadow scale preflight
cd miniapp && pnpm test                                    # Mini App Vitest suite
```

## Shared test support

- `tests/support/factories.py` and `tests/support/fakes.py`: canonical domain/DTO/account factories and in-memory test doubles reused across unit and integration suites.
- `tests/integration/fake_aster.py`: strict in-memory Aster V3 exchange simulator (balances, ONE_WAY/HEDGE fills, `STOP_MARKET`/`closePosition`, leverage, margin mode, 503/timeout/`-2019` fault injection).
- `tests/testnet/support/`: `builder_live.py` (`wallet.txt` parser, testnet guard, signed reads, flatten), `app_live.py` (controlled `App` admission without background master WS), `live_acceptance.py`, and `live_matrix.py`.

## Suite contracts by package

| Directory | Scope and pinned invariants |
|---|---|
| `unit/domain/`, `unit/risk/`, `unit/master/`, `unit/bridge/` | `_DecimalStrict` coercion, `PositionKey`, pure sizing (`floor_to_step`, `entry_quantity`, `deposit_share_quantity`, `deposit_share_scale_in_delta`, `post_fill_cap`, `scaled_reduce`, `margin_check`, `reserve_account_budget`, liquidation guard), `MasterProjector` event ordering, `AU`-before-`TRADE` healing, flip episode boundaries, and `SignalBridgeSource`/`SignalBridgeServer` auth, monotonic `(epoch,seq)` watermark, alias resolution, scrolled freeze, and stale close-only guards. |
| `unit/trading/` | Exhaustive `Planner` DAG transitions (`SET_MARGIN_TYPE` to `SET_LEVERAGE` to `MARKET_OPEN`, `ADJUST_MARGIN`, Rule 9 protection convergence), `Executor` journal/idempotency/`UNKNOWN` 3-way resolver/boot recovery, `Coordinator` fan-out/pause/external-close latch (`#60` to `#62`)/`preserve_master_ref`/1:1 Boost Mode/Re-Entry Prompt/auto-reentry, `LeverageManager` RAM control plane, `FollowerRegistry` CoW publish, `Reconciler` 0-command idempotency, `BuilderAttribution` (`-5026`-only boundary). |
| `unit/aster/`, `unit/credentials/`, `unit/storage/` | Trading/Agent/Builder/History REST wire contracts (including `modify_position_margin` and `EX-2` GET retries), EIP-712 trading (`714`/`1666`) and registration (`56`) signing, `UserStream` backoff/rotation, `SlidingWindowLimiter`, `ShadowExchange`, `AESGCM-v2` AAD encryption + v1 fallback + signer caching, SQLite migrations (`0..65`, upgrade continuity from legacy lineages including v60/v61/v62 quarantine and v65 `reentry_prompts`), repository roundtrips, and `PRAGMA data_version` cache sync. |
| `unit/history/` | Serial boundary capture, stable episode `public_ref` replay across restarts and mode switches (`HEDGE` vs `ONE_WAY`), `read_windows` gap proofs, leg-keyed protection fold, pro-rata accounting, bounded money reads (`COMMISSION` 500 to 850 ms pre-fill lead), `builder_fee_policy` stamp, and 7-day-chunked `backfill-income`. |
| `unit/application/`, `unit/onboarding/` | `UserApplicationService` authorization/ownership/controls/status/account-builder/history contracts, `Stage2Process` start/stop order, transport-neutral emergency flatten, direct (testnet-only) and 4-state Builder onboarding (`PREPARED` to `COMMITTED`), same-signer reauthorization, and `SEC-01` through `SEC-18` security regressions. |
| `unit/telegram/`, `unit/miniapp/`, `unit/notifications/`, `unit/cli/`, `unit/test_*.py` | Telegram dispatcher, `P0-TG-FSM` preemption and secret cleanup, captcha/access/reentry/admin routers, 30/100 concurrency scale gate, Mini App 27 POST routes, security headers, rate limits, first-frame WS auth (`4001`/`4003`/`4009`/`1008`), `MiniAppLiveHub`, `format_user_event` cards, `SqliteEpisodeMoneyReader` net-PnL send-time rerender, durable outbox delivery/cursor, CLI subcommands, `wallet.txt` parser, `App` lifecycle, and script guards (`check_mark_stream`, `manual_master_order`, `provision_scale_testnet`, `run_mainnet_pentagon_e2e`). |
| `integration/` | Full engine stack over `FakeAster` (`test_end_to_end_fake.py`, `test_signal_bridge_e2e_fake.py`, `test_acceptance_gate.py`, `test_boot_fail_closed.py`), real aiohttp + MockTransport Builder onboarding (`test_miniapp_builder_flow.py`), SQL-side activity pagination (`test_stage2_adapters.py`), cross-track security/live/PnL Seams A through E (`test_phase2_seams.py`), snapshot tuple contract, and `CT_LOAD=1` shadow scale preflight (`test_shadow_scale.py`). |
| `replay/` | `test_projector_replay_fixtures.py` replays `replay/fixtures/*.json` (`order_trade_new`, `order_trade_fill_open`, `order_trade_fill_close`, `account_update`, `account_config_update`, `margin_call`) through `MasterProjector.apply_raw` and asserts exact snapshots. |
| `testnet/` | Signed live Aster Testnet acceptance suites: core ONE_WAY/HEDGE/margin-mode/external-close E2E (`test_one_way_engine_e2e.py`, `test_signed_scenarios.py`), cross-repo Pentagon Signal Bridge S1–S9 (`test_pentagon_bridge_live_e2e.py`), leverage control plane, Builder onboarding/reauth/stale-`-5026`/attribution/fee-accounting, pre-mainnet Packages A through G (`test_pre_mainnet_*_live.py`), Mini App P2.1 to P2.6 + live stream/mark/cadence/net-close-card acceptance, and history capture/mode-switch acceptance. |

## Isolation and conventions

- Default offline pytest runs hermetically with zero network and zero real keys: per-test `tmp_path` SQLite + `await db.migrate()`, `respx` HTTP mocks, `FakeAster`/`ShadowExchange`, and synthetic `0x..` keys.
- `asyncio_mode=auto` is configured in `pyproject.toml`. Naming follows `test_<module>_<behavior>.py` (plus `test_live_*_acceptance.py`, `test_builder_*_live.py`, `test_pre_mainnet_*_live.py`, `test_history_*_live.py` under `testnet/`).
- Every verification report states where it ran (offline suite, targeted subset, shadow scale, or signed Testnet) and how a narrower run differs from the full gate. Never assert secret values or signatures in tests.

## Signed Testnet protocol and live gotchas

- **Double gating and serialization**: `tests/conftest.py` marks every file under `tests/testnet/` with `pytest.mark.testnet` and skips unless `CT_TESTNET=1`. Scale load also checks `CT_LOAD=1`. A process-wide file lock serializes signed runs on shared accounts.
- **Disposable accounts and cleanup**: Aster Testnet accounts hold zero real value (faucet refills 1000 test USDT + 1000 test ASTER daily). Standing constraints are `CT_ALLOW_MAINNET=false`, scratch DBs via `sqlite3.backup` (never prod DB), and flat-with-zero-open-orders cleanup in `finally`.
- **`wallet.txt` literal format** (repo root, git-ignored, `0600`): parsed by `cli/wallet.py:parse_wallet_file`. Section blocks (`main`, `copyc1`, `copyc2`, `copyc3`, `builder`, `builder-gate`) use literal field labels `evm adress:`, `api wallet adress:`, `privte key:`, and optional `main privte key:`. Keep the literal spelling intact.
- **Testnet book liquidity**: the testnet `BTCUSDT` book frequently triggers `-4131 PERCENT_PRICE`; multi-cycle soak and load campaigns target `SOLUSDT`.
- **Live `.env` isolation (`pentagon-boost`)**: Pydantic `Settings()` reads cwd `.env` (`CT_MASTER_SOURCE=signal_bridge`, `CT_ALLOW_DYNAMIC_SYMBOLS=true`); override `CT_MASTER_SOURCE=aster_ws CT_ALLOW_DYNAMIC_SYMBOLS=false` when running full backend pytest inside a live worktree.
- **Live test gotchas**:
  - `test_live_net_close_card_acceptance.py`: outbox queries must use `SELECT *` so the send-time renderer receives `account_id` and `trade_ref`; bind the assertion to the follower's own close fill in `follower_episode_allocations`, and flatten any retargeted `NET_CARD_ACCOUNT` (e.g. `copyc2` for USDT fees) before opening.
  - `test_history_mode_switch_live.py`: requires >60s quiet gaps (exceeding import overlap) before accepting each book switch; `MODE_SWITCH_ACCOUNT` and `MODE_SWITCH_QUIET_MS` configure overrides.
  - `test_live_stream_health_acceptance.py`: drop the socket via a plain-TCP local CONNECT proxy (wrapping upstream in TLS fails with `WRONG_VERSION_NUMBER`); never call `DELETE /fapi/v3/listenKey`, which kills any running bot on the same account.
  - `test_history_acceptance_live.py`: requires an exclusive account window (flat, zero open orders, zero fills in the previous 5 minutes).
