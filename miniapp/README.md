# ASTER COPY Mini App

Telegram Mini App for Builder authorization, follower account management, and live viewing of positions, trade history, and activity over the shared `UserApplicationService`. Stack: Vite 8, React 19, TypeScript, and vanilla CSS tokens (`src/index.css` and `src/styles/`).

## Screens and live mode

1. **Session gate**: server-derived access states (`loading`, `pending`, `rejected`, `invalid`, `recovery_required`).
2. **Builder wizard**: trust rail (`Кошелёк`, `Agent`, `Builder`, `Сверка`), pre-signature permission and fee inspection, and one combined EIP-712 `approveAgent` signature (chainId 56).
3. **Success**: paused-connection confirmation and authorization expiry summary.
4. **AppShell**: 4 root tabs (`Главная`, `Позиции`, `Активность`, `Настройки`) plus nested screens (Risk, Notifications, System Status, Account Builder, Security, Help, Trade List, Trade Detail).

Live updates arrive over an authenticated single-use-ticket WebSocket using first-frame auth (`{"type":"auth","ticket":"..."}`). On disconnect, the last confirmed snapshot stays on screen behind the stale rail; no manual refresh button exists, and pull-to-refresh at the top of the shell is the sole manual refresh path.

## Local development

```bash
pnpm install
pnpm build                                   # builds dist/ served by the backend at /miniapp/
VITE_DEV_USER_ID=<telegram_id> pnpm dev      # HMR with /miniapp/api proxy to 127.0.0.1:8080
```

Launch the full stack with tunnel and Telegram menu-button convergence from the repo root via `./scripts/dev-up.sh`. For browser testing outside Telegram, set `CT_MINIAPP_DEV_UNSIGNED=true` and `CT_MINIAPP_DEV_USER_ID=<telegram_id>` in `.env` (loopback and Testnet only; `vite build` fails closed if `VITE_DEV_USER_ID` is set).

## WalletConnect in Telegram WebView

Telegram WebView does not inject `window.ethereum`, so wallet connection falls back to a lazy `@walletconnect/ethereum-provider` chunk. Provide a Reown Cloud project ID at build time to enable it:

```bash
VITE_WC_PROJECT_ID=<project_id> pnpm build
```

Without `VITE_WC_PROJECT_ID`, only injected EIP-1193 providers are available.

## Checks

```bash
pnpm lint       # oxlint
pnpm test       # vitest run
pnpm build      # tsc -b && vite build (0 .map files in dist/)
```

Detailed frontend architecture and cache/live contracts live in [miniapp/AGENTS.md](AGENTS.md) and [docs/ARCHITECTURE.md](../docs/ARCHITECTURE.md).
