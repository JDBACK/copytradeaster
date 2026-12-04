# Product

<!-- impeccable:product-schema 1 -->

## Platform

Private Telegram bot and 4-tab Telegram Mini App (`Главная`, `Позиции`, `Активность`, `Настройки`) over one shared `UserApplicationService`. Positions, PnL, trade history, and runtime status update automatically over an authenticated live channel without a manual refresh button.

## Users

- **Follower**: connects a dedicated Aster Futures V3 account, configures the Stop-loss risk percentage (`risk_percent`), pauses or resumes copying, manages account lifecycle, and receives notifications.
- **Operator (master trader)**: monitors shared runtime health, controls global pause, triggers reconciliation, approves or revokes user access, and executes emergency flatten. Per-account emergency remains an internal control-core mechanism not exposed in end-user UI.

The active fail-closed launch cap is 10 REAL followers (`CT_MAX_FOLLOWERS=10`). Scaling to 30 through 100 followers remains a future milestone gated by separate load verification.

## Product purpose

Copytradeaster mirrors one master trader's target position state onto connected follower accounts on Aster Futures V3. A follower connects an account without learning internal architecture, immediately sees copy readiness and current risk, and safely manages pause state, trade history, and notifications.

## Positioning

The system replicates target position state rather than master commands. WebSocket streams act as fast triggers, while authoritative REST snapshots, a durable execution journal, and periodic reconciliation restore exact state across retries, failures, and restarts.

## Operating context

- **Telegram bot**: compact inline screens anchored below a message; slash commands (`/start`, `/menu`, `/cancel`, `/help`) provide entry and FSM recovery.
- **Telegram Mini App**: runs on the same application layer as the bot without duplicating business logic.
- **Live updates**: no manual refresh button exists; updates arrive over the live channel, the last confirmed snapshot stays visible during disconnects, the `Нет связи` rail appears only after actual channel silence past deadline, and pull-to-refresh at the top of the shell is the sole manual refresh gesture.
- **Network scope**: development and acceptance run on Aster Futures Testnet; Mainnet stays locked behind fail-closed `CT_ALLOW_MAINNET=false` until explicit owner sign-off.
- **Runtime footprint**: one Python/asyncio process and SQLite WAL serve the trading engine, Telegram bot, outbox worker, history worker, and Mini App server.

## Capabilities and constraints

- One master account and up to 10 REAL followers under the launch cap.
- Mini App onboarding uses one combined EIP-712 `ApproveAgent` signature (Builder fields included, chainId 56, `CT_MAX_FEE_RATE=0.0001`, hard Futures cap `0.001`); the main wallet private key never leaves the user's wallet, and the backend generates and encrypts the signer (`AESGCM-v2` AAD). Separate `approveBuilder` remains legacy CLI only.
- Direct V3 credential entry in Telegram is allowed on Testnet only and disabled in production.
- Followers configure only Stop-loss monetary risk (`risk_percent`). Leverage is chosen automatically from signed `leverageBracket` data within operator and safety caps.
- The engine authoritatively mirrors master `CROSSED`/`ISOLATED` margin mode from `positionRisk`. In `ISOLATED`, entries and growth require collateral of at least `2x` fee-buffered Stop risk plus the liquidation guard; Multi-Assets mode is never switched automatically.
- Any manual or external full close of a follower position during an active master episode latches a durable re-entry block until the next master trade (see [docs/EXTERNAL_FOLLOWER_CLOSE_POLICY.md](docs/EXTERNAL_FOLLOWER_CLOSE_POLICY.md)).
- Account-owned history (open/closed trades, detail views with fills/events, activity feed) exposes only opaque refs and safe aggregates. Closed trades render a single proven net PnL when complete, or honest gross when coverage is incomplete or fees are non-USDT.
- Emergency actions are admin-only; Telegram handlers and Mini App transport never call Aster trading endpoints directly.

## Brand commitments and visual baselines

- Product name: `copytradeaster` / `ASTER COPY`.
- End-user UI language: Russian. Copy is direct, calm, and factual, with no marketing filler or raw technical dumps.
- Approved Mini App design system: Aster dark theme (`miniapp/src/index.css` and `miniapp/src/styles/`), with visual baselines under `docs/reports/acceptance-p27/`, `docs/reports/acceptance-s3/`, and `docs/reports/assets/stage3-mini-app/`.

## Remaining product milestones

1. Explicit owner approval to enable Mainnet (`CT_ALLOW_MAINNET`) and withdraw Builder fees via Builder Center.
2. Product policy for valuing non-USDT commissions (such as ASTER) in net PnL.
3. Optional sub-accounts and PostgreSQL migration only when measured scale requires them.

## Product principles

1. Show current state and the next safe step before offering an action.
2. Keep one business operation and one rule set across Telegram and Mini App.
3. Explain blast radius and require explicit confirmation for dangerous actions.
4. Losing Telegram UI or a notification never alters a trading outcome.
5. Add infrastructure complexity only after measurable need.

Related docs: [docs/ARCHITECTURE.md](docs/ARCHITECTURE.md), [docs/ENGINE_TEST_STATUS_2026-08.md](docs/ENGINE_TEST_STATUS_2026-08.md), [docs/SIMPLIFICATION_ALMANAC.md](docs/SIMPLIFICATION_ALMANAC.md).
