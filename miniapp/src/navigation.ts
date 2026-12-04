export type RootTab = 'home' | 'positions' | 'activity' | 'settings'

export type NestedScreen =
  | { kind: 'risk' }
  | { kind: 'notifications' }
  | { kind: 'system-status' }
  | { kind: 'account-builder' }
  | { kind: 'security' }
  | { kind: 'help' }
  | { kind: 'trade-list'; state: 'open' | 'closed'; period: '7d' | '30d' | 'all'; attention?: boolean }
  | { kind: 'trade-detail'; tradeRef: string }
  | { kind: 'position-detail'; symbol: string; side: 'LONG' | 'SHORT' }

export interface RouteState {
  tab: RootTab
  nested: NestedScreen[]
}

export const ROOT_TABS: readonly RootTab[] = ['home', 'positions', 'activity', 'settings']

export const ROOT_TAB_LABELS: Record<RootTab, string> = {
  home: 'Главная',
  positions: 'Позиции',
  activity: 'Активность',
  settings: 'Настройки',
}

export const initialRoute = (): RouteState => ({ tab: 'home', nested: [] })

export const selectTab = (state: RouteState, tab: RootTab): RouteState =>
  state.tab === tab && state.nested.length === 0 ? state : { tab, nested: [] }

export const pushNested = (state: RouteState, screen: NestedScreen): RouteState =>
  ({ ...state, nested: [...state.nested, screen] })

export const popNested = (state: RouteState): RouteState =>
  state.nested.length === 0 ? state : { ...state, nested: state.nested.slice(0, -1) }

export const currentNested = (state: RouteState): NestedScreen | undefined =>
  state.nested[state.nested.length - 1]

export const positionRoute = (p: { trade_ref?: string | null; symbol: string; side: 'LONG' | 'SHORT' }): NestedScreen =>
  p.trade_ref ? { kind: 'trade-detail', tradeRef: p.trade_ref } : { kind: 'position-detail', symbol: p.symbol, side: p.side }
