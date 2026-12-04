# Miniapp guidelines

Map of `miniapp/`: Vite 8, React 19, and TypeScript follower SPA served by the bot process at `/miniapp/`. The SPA talks to the backend only through 27 POST `/miniapp/api/*` routes (`src/copytradeaster/miniapp/server.py`) plus the authenticated live WebSocket. All business logic lives in `UserApplicationService`.

## Architecture and data flow

Four-tab follower shell (`Главная`, `Позиции`, `Активность`, `Настройки`) with nested Risk, Notifications, SystemStatus, AccountBuilder, Security, Help, TradeList, and TradeDetail screens, plus an out-of-shell onboarding flow (`gate`, `wizard`, `attempt_recovery`, `success`, `home`).

```text
main.tsx -> App.tsx Phase machine (gate | wizard | attempt_recovery | success | home)
  -> sessionDestination(session.ts) maps MiniAppSessionDTO to destination
  -> connected session opens one MiniAppResources owner per session generation
  -> AppShell (navigation.ts tab + nested[] stack) shares that owner across tabs
  -> screens -> useResource / useHistory -> resources.ts -> api.ts (27 POST routes)
  -> live.ts -> POST /miniapp/api/live-ticket -> GET /miniapp/api/live WS
     first-frame {"type":"auth","ticket":...} -> resource invalidation -> weak cache read
```

- Only `home` mounts `AppShell`. Telegram `BackButton` is visible when a nested screen is on top; open `Sheet` dialogs close before the nested route pops.
- Server DTOs hold sole authority. Mutating screens update UI only on server-confirmed responses. Session-scoped mutation locks (`MutationLockStore` in `mutationLocks.ts`) survive Back and remount. Ambiguous write timeouts reconcile through a post-boundary strong read (`useMutation.ts`) and never replay blindly.
- `MiniAppResources` (`resources.ts` with key specs in `resourceEntries.ts`) is a bounded per-session cache owner, with history state isolated in `resources.history` (`historyResources.ts`). Weak and strong singleflight, generations, invalidations, and write barriers stop stale reads from overwriting confirmed mutations. Any `401` or `invalid_session` hard-disposes the owner and returns to `SessionGate`.
- Live invalidations carry only resource keys, revision, `captured_at`, and transport health. A **quote** tick marks DTOs `quoteStale` without fencing an in-flight read and stays weak (`refresh=false`) even on cold start; **state** publications still fence. Live re-reads target only visible consumers (`setActive` refcount), so hidden keep-alive tabs issue zero background calls.
- `telegram.ts` is the sole `window.Telegram` boundary (initData, haptics, close, BackButton, Bot API 7.7+ `disableVerticalSwipes`/`enableVerticalSwipes`).

## Key modules

| Area | Files and contracts |
|---|---|
| Shell and routing | `main.tsx` (imports `index.css` + `styles/{shell,screens,risk-history}.css`), `App.tsx`, `navigation.ts` (4 root tabs + nested routes), `session.ts`, `components/AppShell.tsx`, `useShellNavigation.ts` |
| Transport and live | `api.ts` (27 POST methods, 15s `AbortController` default timeout / 45s on `builderSubmit`, safe `invalid_response`), `live.ts` (first-frame auth, close codes `4001`/`4003`/`4009`/`1008`, `established`-gated `revisionGap`, per-process `epoch`, heartbeat/stale deadline), `liveStatus.ts`, `components/LiveStatus.tsx` |
| Cache and hooks | `resources.ts`, `resourceEntries.ts`, `resourceScopeContext.ts`, `useResource.ts` (`useResource`, `useResourceScreen`, `useLiveSnapshot`), `useSelfHeal.ts` (`errorRevision`-tracked backoff ladder that resets only when a read succeeds), `historyResources.ts`, `historyValidation.ts`, `useHistory.ts`, `settingsPrefetch.ts` (max 2 concurrent weak reads) |
| Mutations and UX | `mutationLocks.ts` (`MutationLockStore`), `useMutation.ts`, `usePaging.ts` (loading state bound to user tap only), `useAge.ts` (live ticking server verdict age), `pullToRefresh.ts`, `components/PullToRefresh.tsx` |
| Wallet and onboarding | `wallet.ts` (injected EIP-1193 first, lazy WalletConnect second via `VITE_WC_PROJECT_ID`, BSC chain 56, WYSIWYS `validateApproveAgentTypedData`), `wizard.ts`, `trustSteps.ts`, `accountBuilder.ts`, `useAccountBuilderActions.ts` |
| Shared UI and format | `components/ui.tsx` (`ScreenFrame`, `AccountBrand`, `NetworkBadge`, `TrustRail`, `Sheet`, `Row`, `ErrorBox`, `Check`), `components/icons.tsx` (inline SVGs), `components/RiskRuler.tsx`, `riskRuler.ts`, `riskRulerController.ts`, `components/{PositionSummaryCard,TradeSummaryCard,TradeEventRow}.tsx`, `statusTones.ts` (`failedCountTone`, `formatAge`), `errors.ts` (`describeError`), `format.ts`, `protectionWarning.ts` |
| Screens and view-models | `screens/{SessionGate,BuilderWizard,BuilderAttemptRecovery,SuccessScreen,InfoScreens}.tsx`; follower screens `HomeScreen` (+`home.ts`), `PositionsScreen`, `ActivityScreen` (+`activityView.ts`), `RiskScreen` (+`riskView.ts`), `SettingsScreen` (+`settingsView.ts`), `NotificationsScreen` (tone helper `failedCountTone` in `statusTones.ts`), `SystemStatusScreen` (+`systemStatus.ts`), `AccountBuilderScreen`, `TradeListScreen`, `TradeDetailScreen` (+`tradeView.ts`) |

## Styling and build rules

- Vanilla CSS tokens live in `src/index.css` (`--canvas #070707`, `--champagne #f2c98d`, radii, safe-area variables), with layout split cleanly into `src/styles/shell.css`, `src/styles/screens.css`, and `src/styles/risk-history.css`.
- `vite.config.ts` enforces `base: '/miniapp/'`, `/miniapp/api` proxy to `127.0.0.1:8080` (`VITE_API_TARGET` override), `sourcemap: false`, and a fail-closed build guard rejecting `VITE_DEV_USER_ID` in production builds.
- Linting uses Oxlint (`pnpm lint`), never ESLint. TypeScript uses `erasableSyntaxOnly` and `noUnused*`.

## UX and safety invariants

- **No manual refresh button**: routine re-reads stay invisible (`snapshot.stale` is a cache flag, never painted as outage). `LiveStatus` renders only when the channel is silent past its deadline; the verdict sits in `role="status"` while the ticking age sits outside so screen readers announce the outage once. Pull-down at scroll top (`PullToRefresh`) is the sole manual refresh path.
- **One voice per fact**: `railSpeaks()` (`live.ts`) lets the shell rail speak for transport outages while last-good data stays visible, suppressing duplicate per-screen error or staleness banners without hiding failed mutations or empty-data states.
- **Backend-owned copy and secret safety**: Activity rows arrive pre-formatted from `notifications/trade_cards.format_user_event`; engine codes and raw payloads never render in the browser. Addresses are masked, private keys never enter the SPA, and read-only screens contain no trading controls.
- **Single trade result**: `TradeDetailScreen` renders proven net PnL when `result_state === 'net_complete'`, otherwise honest gross without a competing second result line.

## Commands and testing

```bash
cd miniapp
pnpm install       # deps; pass VITE_WC_PROJECT_ID at build time for WalletConnect chunk
pnpm dev           # HMR dev server proxying /miniapp/api to :8080
pnpm lint          # oxlint (0 warnings, 0 errors)
pnpm test          # vitest run (current suite counters live only in ../docs/ENGINE_TEST_STATUS_2026-08.md)
pnpm build         # tsc -b && vite build -> dist/ (0 .map files)
```

Shared test builders, deferred promises, and mocked API helpers live in `miniapp/test/fixtures.ts`. Tests follow three styles under `src/**/*.test.{ts,tsx}`:
1. **Pure VM** (`environment: 'node'`): direct helper assertions (`home`, `navigation`, `session`, `wallet`, `wizard`, `live`, `pullToRefresh`, `riskRuler`, `historyValidation`, `format`, `errors`).
2. **Static contract** (`renderToStaticMarkup`): canned-DTO markup, read-only and secret-free assertions, plus `tradeResult.test.tsx` (pins single-result rule and source-guards `TradeDetailScreen`).
3. **Behavior** (`jsdom` + Testing Library with mocked `api.*`): resource fencing, Settings prefetch, mutation recovery, `RiskRuler`, `PullToRefresh`, `outageVoice`, `pagingFeedback`, `securityHardening`, and 50-cycle `appShellKeepAlive`.
