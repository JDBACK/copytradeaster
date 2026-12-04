import { useCallback, useRef, type ReactNode } from 'react'
import type { AuthContext } from '../api'
import { ROOT_TABS, ROOT_TAB_LABELS, type NestedScreen } from '../navigation'
import { MiniAppResources } from '../resources'
import { AccountBuilderScreen } from '../screens/AccountBuilderScreen'
import { ActivityScreen } from '../screens/ActivityScreen'
import { HomeScreen } from '../screens/HomeScreen'
import { HelpScreen, SecurityScreen } from '../screens/InfoScreens'
import { NotificationsScreen } from '../screens/NotificationsScreen'
import { PositionsScreen } from '../screens/PositionsScreen'
import { RiskScreen } from '../screens/RiskScreen'
import { SettingsScreen } from '../screens/SettingsScreen'
import { SystemStatusScreen } from '../screens/SystemStatusScreen'
import { PositionDetailScreen, TradeDetailScreen } from '../screens/TradeDetailScreen'
import { TradeListScreen } from '../screens/TradeListScreen'
import { useScreenResources } from '../useResource'
import { useShellNavigation } from '../useShellNavigation'
import { NavIcon } from './icons'
import { LiveStatus } from './LiveStatus'
import { PullToRefresh } from './PullToRefresh'
import { Sheet } from './ui'

export function AppShell({
  auth, resources: providedResources, banner, onNotConnected, accountMasked, launchRef = null, environment,
}: {
  auth: AuthContext; launchRef?: string | null; environment?: string | null
  resources?: MiniAppResources; banner?: ReactNode; onNotConnected: () => void; accountMasked?: string | null
}) {
  const resources = useScreenResources(providedResources, auth)
  const contentRef = useRef<HTMLDivElement | null>(null)
  const nav = useShellNavigation(resources, launchRef, contentRef)
  const handlePullRefresh = useCallback(() => resources.pullRefresh(), [resources])
  const shared = { auth, resources, environment, foregroundSignal: nav.foregroundSignal }
  const activeTab = (tab: string) => nav.route.tab === tab && !nav.nested
  const homeActive = activeTab('home')
  const positionsActive = activeTab('positions')
  const activityActive = activeTab('activity')
  const settingsActive = activeTab('settings')

  return (
    <div className="shell">
      {banner}
      <LiveStatus resources={resources} />
      <PullToRefresh scroller={contentRef} onRefresh={handlePullRefresh} />
      <div className="shell-content" ref={contentRef}>
        <div hidden={!homeActive}>
          <HomeScreen
            {...shared} onNotConnected={onNotConnected} active={homeActive} onReady={nav.handleHomeReady}
            onMutated={nav.handleHomeMutated} onOpen={nav.openNested} onTab={nav.handleTab} setBackOverride={nav.setRootBackOverride}
          />
        </div>
        <div hidden={!positionsActive}>
          <PositionsScreen
            {...shared} accountMasked={accountMasked} active={positionsActive}
            warm={nav.warmReady || nav.visited.has('positions')} onOpen={nav.openNested}
          />
        </div>
        <div hidden={!activityActive}>
          <ActivityScreen
            {...shared} onOpen={nav.openNested} accountMasked={accountMasked} active={activityActive}
            warm={nav.warmReady || nav.visited.has('activity')} invalidateSignal={nav.activityInvalidation}
          />
        </div>
        <div hidden={!settingsActive}>
          <SettingsScreen
            {...shared} accountMasked={accountMasked} onOpen={nav.openNested} onNotConnected={onNotConnected}
            active={settingsActive} warm={nav.warmReady || nav.visited.has('settings')}
          />
        </div>
        {nav.route.nested.map((screen, index) => {
          const isTop = index === nav.route.nested.length - 1
          return (
            <div key={nav.renderEntryKeys[index]} hidden={!isTop} data-nested-surface={isTop ? '' : undefined}>
              <NestedRoute
                {...shared} nested={screen} accountMasked={accountMasked} onNotConnected={onNotConnected}
                onOpen={nav.openNested} active={isTop} onActivityInvalidated={nav.handleHomeMutated}
                onRiskDirtyChange={nav.setRiskDirty} setBackOverride={nav.setNestedBackOverride}
              />
            </div>
          )
        })}
        {nav.leaveIntent && (
          <Sheet
            title="Отменить изменения?"
            body="Новое значение риска ещё не сохранено. При выходе выбранное значение будет потеряно."
            onClose={() => nav.setLeaveIntent(null)}
          >
            <button type="button" className="btn btn-danger" onClick={nav.confirmLeave}>Выйти без сохранения</button>
            <button type="button" className="btn btn-secondary" onClick={() => nav.setLeaveIntent(null)}>Остаться</button>
          </Sheet>
        )}
      </div>
      <nav className="bottom-nav" aria-label="Основная навигация">
        {ROOT_TABS.map((tab) => (
          <button
            key={tab} type="button" className={`nav-item${nav.route.tab === tab ? ' active' : ''}`}
            aria-current={nav.route.tab === tab ? 'page' : undefined} onClick={() => nav.handleTab(tab)}
          >
            <NavIcon tab={tab} />
            <span>{ROOT_TAB_LABELS[tab]}</span>
          </button>
        ))}
      </nav>
    </div>
  )
}

export function NestedRoute({
  nested, auth, resources, accountMasked, environment, onNotConnected, onActivityInvalidated,
  foregroundSignal, onRiskDirtyChange, setBackOverride, onOpen = () => {}, active = true,
}: {
  nested: NestedScreen; onOpen?: (route: NestedScreen) => void; active?: boolean; auth: AuthContext
  resources?: MiniAppResources; accountMasked?: string | null; environment?: string | null
  onNotConnected?: () => void; onActivityInvalidated?: () => void; foregroundSignal?: number
  onRiskDirtyChange?: (dirty: boolean) => void; setBackOverride?: (handler: (() => boolean) | null) => void
}) {
  const base = { auth, resources, accountMasked, environment, active, foregroundSignal }
  switch (nested.kind) {
    case 'trade-list': return resources ? <TradeListScreen resources={resources} route={nested} onOpen={onOpen} active={active} foregroundSignal={foregroundSignal} /> : null
    case 'trade-detail': return resources ? <TradeDetailScreen resources={resources} tradeRef={nested.tradeRef} onOpen={onOpen} active={active} foregroundSignal={foregroundSignal} /> : null
    case 'position-detail': return resources ? <PositionDetailScreen resources={resources} symbol={nested.symbol} side={nested.side} active={active} foregroundSignal={foregroundSignal} /> : null
    case 'risk': return <RiskScreen {...base} onDirtyChange={onRiskDirtyChange} onSaved={onActivityInvalidated} />
    case 'notifications': return <NotificationsScreen {...base} />
    case 'system-status': return <SystemStatusScreen {...base} />
    case 'account-builder': return <AccountBuilderScreen {...base} onNotConnected={onNotConnected ?? (() => {})} setBackOverride={setBackOverride} />
    case 'security': return <SecurityScreen accountMasked={accountMasked} environment={environment} />
    case 'help': return <HelpScreen accountMasked={accountMasked} environment={environment} onOpen={onOpen} />
    default: return null
  }
}
