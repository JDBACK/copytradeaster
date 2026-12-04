import { act } from 'react'
import { vi } from 'vitest'
import { api } from '../src/api'
import type { LiveUpdate } from '../src/live'
import type { MiniAppResources } from '../src/resources'
import type {
  AccountBuilderDTO, ActivityFeedPage, BuilderPrepareDTO, DashboardDTO, MiniAppSessionDTO,
  MoneyComponent, NotificationSettingsDTO, PositionPageDTO, PositionSummaryDTO, RiskDTO,
  StatusDTO, TradeListItem,
} from '../src/types'
import * as wallet from '../src/wallet'

export const AUTH = { initData: 'signed-test' }
export const noop = () => {}
export const TEST_USER = '0x1111000000000000000000000000000000001111'
export const TEST_AGENT = '0x2222000000000000000000000000000000002222'
export const TEST_BUILDER = '0x2576e9E40A9280721CC15c57BA2F2E1C1c536EF8'

export function deferred<T>() {
  let resolve!: (value: T) => void
  let reject!: (reason?: unknown) => void
  const promise = new Promise<T>((res, rej) => { resolve = res; reject = rej })
  return { promise, resolve, reject }
}

export async function flush(turns = 2): Promise<void> {
  for (let i = 0; i < turns; i += 1) await Promise.resolve()
}

export function installJsdomPolyfills(): void {
  if ((globalThis as { CSS?: unknown }).CSS === undefined) {
    ;(globalThis as { CSS?: unknown }).CSS = { escape: (v: string) => v }
  }
  if (typeof Element !== 'undefined' && typeof Element.prototype.scrollTo !== 'function') {
    Element.prototype.scrollTo = () => {}
  }
  if (typeof window !== 'undefined' && typeof window.requestAnimationFrame !== 'function') {
    window.requestAnimationFrame = (cb: FrameRequestCallback): number =>
      window.setTimeout(() => cb(performance.now()), 16) as unknown as number
    window.cancelAnimationFrame = (handle: number): void => window.clearTimeout(handle)
  }
}

export function installBackButton() {
  let handler: (() => void) | null = null
  const BackButton = {
    show: vi.fn(), hide: vi.fn(),
    onClick: vi.fn((cb: () => void) => { handler = cb }),
    offClick: vi.fn(() => { handler = null }),
  }
  const win = window as unknown as { Telegram?: { WebApp?: Record<string, unknown> } }
  win.Telegram = { WebApp: { ...(win.Telegram?.WebApp ?? {}), BackButton } }
  return { ...BackButton, press: () => { act(() => { handler?.() }) } }
}

export function installTelegramSession(initData = 'signed-tg-data', extra: Record<string, unknown> = {}): void {
  ;(window as unknown as { Telegram?: unknown }).Telegram = {
    WebApp: { initData, ready: vi.fn(), expand: vi.fn(), ...extra },
  }
}

export function applyLiveUpdate(resources: MiniAppResources, event: LiveUpdate): void {
  ;(resources as unknown as { applyLiveUpdate: (update: LiveUpdate) => void }).applyLiveUpdate(event)
}

export function mockWalletAdapter(address = TEST_USER, overrides: Partial<wallet.WalletAdapter> = {}) {
  return vi.spyOn(wallet, 'resolveWalletAdapter').mockResolvedValue({
    kind: 'injected', connect: async () => address, switchToRegistrationChain: async () => {},
    signTypedData: async () => '0xsig', ...overrides,
  })
}

export const makeSession = (o: Partial<MiniAppSessionDTO> = {}): MiniAppSessionDTO => ({
  user_id: 777, access_state: 'approved', environment: 'testnet', connection_state: 'empty', account_connected: false, ...o,
})

export const makeDashboard = (o: Partial<DashboardDTO> = {}): DashboardDTO => ({
  copy_state: 'paused', system_state: 'ready', account_masked: '0xABC…DEF', signer_masked: '0x111…222',
  risk_percent: '0.01', open_positions: 2, notification_enabled: true, is_admin: false,
  snapshot_captured_at: '2026-09-10T00:00:00Z',
  overview: {
    as_of: '2026-09-10T00:00:00Z', freshness: 'fresh', open_count: o.open_positions ?? 2,
    unrealized_pnl_usdt: '0', available_usdt: '100', protected_count: o.open_positions ?? 2, risk_coverage: 'complete',
  },
  ...o,
})

export const makePosition = (o: Partial<PositionSummaryDTO> = {}): PositionSummaryDTO => ({
  symbol: 'BTCUSDT', side: 'LONG', qty: '0.050', entry_price: '59200.00', mark_price: '60150.50',
  unrealized_profit: '47.525', leverage: 20, protection_state: 'protected',
  stop_price: '58000.00', take_profit_price: '64000.00', risk_to_stop_usdt: '60.060', ...o,
})

export const makePositionPage = (o: Partial<PositionPageDTO> = {}): PositionPageDTO => ({
  positions: [], count: o.positions?.length ?? 0, system_state: 'ready',
  snapshot_captured_at: '2026-09-07T12:00:00+00:00', is_stale: false, ...o,
})

export const makeActivityFeed = (o: Partial<ActivityFeedPage> = {}): ActivityFeedPage => ({
  items: [], next_cursor: null, high_water: 10, latest_seq: 10, pending: [], ...o,
})

export const makeRisk = (o: Partial<RiskDTO> = {}): RiskDTO => ({
  risk_percent: '0.01', min: '0.005', max: '0.05', step: '0.005',
  presets: ['0.01', '0.02', '0.03', '0.05'], risk_base: 'available_balance', ...o,
})

export const makeNotifications = (o: Partial<NotificationSettingsDTO> = {}): NotificationSettingsDTO => ({
  enabled: true, pending: 0, failed: 0, last_delivery_at: null, ...o,
})

export const makeStatus = (o: Partial<StatusDTO> = {}): StatusDTO => ({
  state: 'ready', system_state: 'ready', copy_state: 'paused', aster_state: 'ok', permissions_state: 'valid',
  account_masked: '0x3c45…F975', signer_masked: '0x2222…2222', positions_count: 0,
  permissions: { can_read: true, can_perp_trade: true, can_withdraw: false },
  snapshot_captured_at: '2026-09-03T12:00:00+00:00', last_check_at: '2026-09-03T12:00:00+00:00',
  age_seconds: 5, reason: 'none', remediation: null, ...o,
})

export const makeAccountBuilder = (o: Partial<AccountBuilderDTO> = {}): AccountBuilderDTO => ({
  identity_source: 'builder', state: 'verified', reason: 'none', remediation: null,
  account_masked: '0x1111…1111', signer_masked: '0x2222…2222', builder_address_masked: '0x2576…6EF8',
  builder_name: 'copytradeaster', max_fee_rate: '0.0001',
  permission: { can_read: true, can_perp_trade: true, can_withdraw: false },
  agent_expires_at_ms: 2_000_000_000_000, verified_at: '2026-09-03T12:00:00+00:00',
  last_check_at: '2026-09-03T12:00:00+00:00', age_seconds: 0, ...o,
})

export const makePrepare = (o: Partial<BuilderPrepareDTO> = {}): BuilderPrepareDTO => ({
  pending_id: 'pid', user_masked: '0x1111…1111', agent_masked: '0x2222…2222', builder_masked: '0x2576…6EF8',
  builder_name: 'copytradeaster', max_fee_rate: '0.0001', signature_plan: 'combined_approve_agent',
  can_perp_trade: true, can_withdraw: false, agent_expires_at_ms: 1_800_000_000_000, approval_expires_at_ms: 1_700_000_600_000,
  eip712: {
    primaryType: 'ApproveAgent', domain: { name: 'AsterSignTransaction', version: '1', chainId: 56 },
    message: {
      User: TEST_USER, AgentAddress: TEST_AGENT, Builder: TEST_BUILDER, BuilderName: 'copytradeaster',
      MaxFeeRate: '0.0001', CanPerpTrade: true, CanSpotTrade: false, CanWithdraw: false, AsterChain: 'Testnet',
    },
    types: {},
  },
  ...o,
})

export const makeTrade = (o: Partial<TradeListItem> = {}): TradeListItem => ({
  trade_ref: 'trade-1', symbol: 'BTCUSDT', quantity_asset: 'BTC', side: 'LONG', state: 'closed', source: 'copy',
  opened_at: '2026-09-13T01:00:00Z', closed_at: '2026-09-13T02:00:00Z', executed_qty: '0.002',
  realized_pnl_gross_usdt: '10', net_pnl_usdt: null, quality: 'complete', result_state: 'gross_only',
  money: null, average_entry: '60000', average_exit: '60005', ...o,
})

export const makeMoney = (known: string, state: MoneyComponent['state'] = 'complete'): MoneyComponent => ({
  known_amount: known, state, issues: [],
})

export function mockShellApis(o: {
  dashboard?: DashboardDTO; positions?: PositionPageDTO; activityFeed?: ActivityFeedPage
  risk?: RiskDTO; notifications?: NotificationSettingsDTO; status?: StatusDTO; accountBuilder?: AccountBuilderDTO
} = {}) {
  return {
    dashboard: vi.spyOn(api, 'dashboard').mockResolvedValue(o.dashboard ?? makeDashboard()),
    positions: vi.spyOn(api, 'positions').mockResolvedValue(o.positions ?? makePositionPage()),
    activityFeed: vi.spyOn(api, 'activityFeed').mockResolvedValue(o.activityFeed ?? makeActivityFeed()),
    risk: vi.spyOn(api, 'risk').mockResolvedValue(o.risk ?? makeRisk()),
    notifications: vi.spyOn(api, 'notifications').mockResolvedValue(o.notifications ?? makeNotifications()),
    status: vi.spyOn(api, 'status').mockResolvedValue(o.status ?? makeStatus()),
    accountBuilder: vi.spyOn(api, 'accountBuilder').mockResolvedValue(o.accountBuilder ?? makeAccountBuilder()),
  }
}
