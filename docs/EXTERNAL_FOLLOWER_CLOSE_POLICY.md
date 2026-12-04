# External Follower Close Policy

Status: implemented and verified offline and on signed Aster Testnet (decision date: 2026-09-12; upgrade continuity closed 2026-09-13).

## Product rule

If a follower's position closes outside the engine (manual close, liquidation, or ADL) while the master still holds the active trade episode, the engine treats the follower as opted out of that episode and refuses automatic re-entry.

After detecting that transition, the engine must:

1. keep the affected follower leg flat;
2. block automatic `MARKET_OPEN` for the same master `trade_id`;
3. persist the block across periodic sweeps and process restarts;
4. if the follower manually reopens within the same episode, close that position (`zero-target`) and cancel remaining bot-owned Stop/TP orders without clearing the latch;
5. allow a fresh entry only on a new master episode (`copy_trades.trade_id`) or a separate confirmed re-arm.

The rule applies regardless of P&L sign and is isolated per `(account_id, symbol, position_side, episode_trade_id)`. Other followers and other symbols continue normally.

## Distinguishing four causes of flat state

The engine keeps four flat-state causes strictly separate:

1. **Confirmed engine close**: a new `CONFIRMED` `MARKET_CLOSE` command for the same episode whose stored exchange `executed_qty` (migration `61`) covers the prior authoritative `qty`. Requested quantity and `-2022 already flat` (`executed_qty = 0`) never count as proof.
2. **Engine's own protective fill**: a linked bot-owned Stop or TP confirmed as `FILLED` by the exchange writes a durable `own_protective_filled` marker (migration `61`) for the active episode. Same-episode re-entry stays blocked without raising an external-close latch.
3. **Intentional dust-flat**: proportional reduction below `stepSize` stores a separate sticky `sync_basis.zero_target` marker (migration `12`) distinct from external close.
4. **External or unproven close (`EXTERNAL_OR_UNKNOWN`)**: any full authoritative `non-zero` -> `flat` transition lacking the proofs above latches `external_close_blocked = 1`.

## Code and database schema

- **Migration `60`** (`src/copytradeaster/storage/migrations.py`): adds `episode_trade_id`, `last_observed_qty`, `last_engine_close_key`, `external_close_blocked`, and `external_close_reason` to `sync_basis`.
- **Migration `61`**: adds `execution_commands.executed_qty` and `sync_basis.own_protective_filled`.
- **Migration `62` (upgrade continuity)**: for active episodes upgraded from older versions (`60` or `61`) already observed flat with linked Stop/TP and no stored `FILLED` proof, applies quarantine `external_close_reason = 'UPGRADE_FLAT_CAUSE_UNKNOWN'`. Quarantine never claims a fill was proven, survives a failed `query_order`, and clears on a new master `trade_id`.
- **Noise-resistant observation** (`trading/external_close.py`, `trading/coordinator.py`): observation updates only after a complete authoritative REST snapshot (`balance`, `positionRisk`, `openOrders`). Any REST read failure skips observation updates; Mini App private stream never participates in classification.
- **Episode boundary and notifications**: `CopyTradeRepo.open_trade()` resets the latch only on a new master `trade_id`; `SyncBasisRepo.rearm_external_close()` preserves the persistence seam for future confirmed re-arm. Skip reason `EXTERNAL_FOLLOWER_CLOSE` emits a clear user notification card.

## Invariant matrix (test-covered)

| Scenario | Required behavior |
|---|---|
| Manual follower close (profit, loss, or breakeven) | Latch sets; no repeat `MARKET_OPEN` |
| Manual reopen in the same episode | Leg receives zero-target, reopened qty closes, latch persists |
| Master events on another symbol or periodic reconcile | Blocked leg stays flat |
| `Coordinator`/`Executor` rebuild on the same SQLite DB | Latch reloads from `sync_basis` |
| Master closes old trade and opens a new trade | New `trade_id` clears latch; entry passes normal gates |
| Engine's own Stop or TP triggers | Durable `own_protective_filled` recorded; survives `query_order` failure |
| Upgrade from legacy flat with linked Stop/TP (`#60`/`#61` -> `#62`) | Quarantine `UPGRADE_FLAT_CAUSE_UNKNOWN` set until new `trade_id` |
| Engine dust-close | Sets `zero_target`; external latch stays unset |
| Partial or zero-qty `MARKET_CLOSE` (`-2022`) | Never masks an external transition to flat |
| Transient follower REST read failure | Incomplete snapshot leaves observation unchanged |

Primary regressions: `tests/integration/test_end_to_end_fake.py` (`test_manual_close_blocks_reentry_until_new_episode_and_after_restart`) and signed Testnet `tests/testnet/test_one_way_engine_e2e.py` (`test_external_follower_close_stays_flat_until_next_master_episode`).

## Residual boundaries

1. Confirmed same-episode user re-arm for **manual** closes (`EXTERNAL_OR_UNKNOWN`) is not yet exposed in Telegram, Mini App, or CLI; the standard path remains waiting for the next master trade.
2. For closes caused by the follower's own protective Stop/TP or proven liquidation (`OWN_PROTECTIVE_FILLED`, migration `65`), the downstream `pentagon-boost` branch supports confirmed `Re-Entry Prompt` (`CT_REENTRY_PROMPT_ENABLED=true`, Telegram `/reentry`, live/SL deferral via `stop_usable`, single expired-prompt refresh on SL/entry updates) and optional bounded auto-reentry on proven SL/liquidation stop-outs (`CT_AUTO_REENTRY_ON_STOP_OUT=true`).
3. Full `App`/OS-process restart across this latch remains an open P2 proof gap (verified via `Coordinator`/`Executor` rebuild on shared SQLite).
