/** Follower app shell (Stage 3 part 2, P2.0): exactly four root tabs with a
 * persistent bottom navigation.  Gate/Wizard/Recovery/Success stay outside
 * the shell; nested screens use the Telegram BackButton. */

import { useCallback, useRef, type ReactNode } from 'react'
import type { AuthContext } from '../api'
import { MiniAppResources } from '../resources'
import { useScreenResources } from '../useResource'
import { ROOT_TABS, ROOT_TAB_LABELS, type NestedScreen } from '../navigation'
import { useShellNavigation } from '../useShellNavigation'
import { TradeListScreen } from '../screens/TradeListScreen'
import { TradeDetailScreen, PositionDetailScreen } from '../screens/TradeDetailScreen'
import { Sheet } from './ui'
import { NavIcon } from './icons'
import { AccountBuilderScreen } from '../screens/AccountBuilderScreen'
import { ActivityScreen } from '../screens/ActivityScreen'
import { HelpScreen, SecurityScreen } from '../screens/InfoScreens'
import { HomeScreen } from '../screens/HomeScreen'
import { NotificationsScreen } from '../screens/NotificationsScreen'
import { PositionsScreen } from '../screens/PositionsScreen'
import { RiskScreen } from '../screens/RiskScreen'
import { SettingsScreen } from '../screens/SettingsScreen'
import { SystemStatusScreen } from '../screens/SystemStatusScreen'
import { LiveStatus } from './LiveStatus'
import { PullToRefresh } from './PullToRefresh'

export function AppShell({
  auth,
  resources: providedResources,
  banner,
  onNotConnected,
  accountMasked,
  launchRef = null,
  environment,
}: {
  auth: AuthContext
  launchRef?: string | null
  environment?: string | null
  resources?: MiniAppResources
  banner?: ReactNode
  onNotConnected: () => void
  accountMasked?: string | null
}) {
  const resources = useScreenResources(providedResources, auth)
  const contentRef = useRef<HTMLDivElement | null>(null)
  const nav = useShellNavigation(resources, launchRef, contentRef)
  const handlePullRefresh = useCallback(() => resources.pullRefresh(), [resources])

  const homeActive = nav.route.tab === 'home' && !nav.nested
  const positionsActive = nav.route.tab === 'positions' && !nav.nested
  const activityActive = nav.route.tab === 'activity' && !nav.nested
  const settingsActive = nav.route.tab === 'settings' && !nav.nested

  return (
    <div className="shell">
      {banner}
      <LiveStatus resources={resources} />
      <PullToRefresh scroller={contentRef} onRefresh={handlePullRefresh} />
      <div className="shell-content" ref={contentRef}>
        <div hidden={!homeActive}>
          <HomeScreen
            auth={auth}
            resources={resources}
            environment={environment}
            onNotConnected={onNotConnected}
            active={homeActive}
            onReady={nav.handleHomeReady}
            onMutated={nav.handleHomeMutated}
            onOpen={nav.openNested}
            onTab={nav.handleTab}
            foregroundSignal={nav.foregroundSignal}
            setBackOverride={nav.setRootBackOverride}
          />
        </div>
        <div hidden={!!nav.nested || nav.route.tab !== 'positions'}>
          <PositionsScreen
            auth={auth}
            resources={resources}
            accountMasked={accountMasked}
            environment={environment}
            active={positionsActive}
            warm={nav.warmReady || nav.visited.has('positions')}
            onOpen={nav.openNested}
            foregroundSignal={nav.foregroundSignal}
          />
        </div>
        <div hidden={!!nav.nested || nav.route.tab !== 'activity'}>
          <ActivityScreen
            auth={auth}
            resources={resources}
            onOpen={nav.openNested}
            accountMasked={accountMasked}
            environment={environment}
            active={activityActive}
            warm={nav.warmReady || nav.visited.has('activity')}
            invalidateSignal={nav.activityInvalidation}
            foregroundSignal={nav.foregroundSignal}
          />
        </div>
        <div hidden={!!nav.nested || nav.route.tab !== 'settings'}>
          <SettingsScreen
            auth={auth}
            resources={resources}
            accountMasked={accountMasked}
            onOpen={nav.openNested}
            environment={environment}
            onNotConnected={onNotConnected}
            active={settingsActive}
            warm={nav.warmReady || nav.visited.has('settings')}
            foregroundSignal={nav.foregroundSignal}
          />
        </div>
        {nav.route.nested.map((screen, index) => (
          <div
            key={nav.renderEntryKeys[index]}
            hidden={index !== nav.route.nested.length - 1}
            data-nested-surface={index === nav.route.nested.length - 1 ? '' : undefined}
          >
            <NestedRoute
              nested={screen}
              auth={auth}
              resources={resources}
              accountMasked={accountMasked}
              environment={environment}
              onNotConnected={onNotConnected}
              onOpen={nav.openNested}
              active={index === nav.route.nested.length - 1}
              onActivityInvalidated={nav.handleHomeMutated}
              foregroundSignal={nav.foregroundSignal}
              onRiskDirtyChange={nav.setRiskDirty}
              setBackOverride={nav.setNestedBackOverride}
            />
          </div>
        ))}
        {nav.leaveIntent && (
          <Sheet
            title="Отменить изменения?"
            body="Новое значение риска ещё не сохранено. При выходе выбранное значение будет потеряно."
            onClose={() => nav.setLeaveIntent(null)}
          >
            <button type="button" className="btn btn-danger" onClick={nav.confirmLeave}>
              Выйти без сохранения
            </button>
            <button
              type="button"
              className="btn btn-secondary"
              onClick={() => nav.setLeaveIntent(null)}
            >
              Остаться
            </button>
          </Sheet>
        )}
      </div>
      <nav className="bottom-nav" aria-label="Основная навигация">
        {ROOT_TABS.map((tab) => (
          <button
            key={tab}
            type="button"
            className={`nav-item${nav.route.tab === tab ? ' active' : ''}`}
            aria-current={nav.route.tab === tab ? 'page' : undefined}
            onClick={() => nav.handleTab(tab)}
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
  nested,
  auth,
  resources,
  accountMasked,
  environment,
  onNotConnected,
  onActivityInvalidated,
  foregroundSignal,
  onRiskDirtyChange,
  setBackOverride,
  onOpen = () => {},
  active = true,
}: {
  nested: NestedScreen
  onOpen?: (route: NestedScreen) => void
  active?: boolean
  auth: AuthContext
  resources?: MiniAppResources
  accountMasked?: string | null
  environment?: string | null
  onNotConnected?: () => void
  onActivityInvalidated?: () => void
  foregroundSignal?: number
  onRiskDirtyChange?: (dirty: boolean) => void
  setBackOverride?: (handler: (() => boolean) | null) => void
}) {
  const handleNotConnected = onNotConnected ?? (() => {})
  switch (nested.kind) {
    case 'trade-list':
      return resources ? (
        <TradeListScreen
          resources={resources}
          route={nested}
          onOpen={onOpen}
          active={active}
          foregroundSignal={foregroundSignal}
        />
      ) : null
    case 'trade-detail':
      return resources ? (
        <TradeDetailScreen
          resources={resources}
          tradeRef={nested.tradeRef}
          onOpen={onOpen}
          active={active}
          foregroundSignal={foregroundSignal}
        />
      ) : null
    case 'position-detail':
      return resources ? (
        <PositionDetailScreen
          resources={resources}
          symbol={nested.symbol}
          side={nested.side}
          active={active}
          foregroundSignal={foregroundSignal}
        />
      ) : null
    case 'risk':
      return (
        <RiskScreen
          auth={auth}
          resources={resources}
          accountMasked={accountMasked}
          environment={environment}
          active={active}
          foregroundSignal={foregroundSignal}
          onDirtyChange={onRiskDirtyChange}
          onSaved={onActivityInvalidated}
        />
      )
    case 'notifications':
      return (
        <NotificationsScreen
          auth={auth}
          resources={resources}
          accountMasked={accountMasked}
          environment={environment}
          active={active}
          foregroundSignal={foregroundSignal}
        />
      )
    case 'system-status':
      return (
        <SystemStatusScreen
          auth={auth}
          resources={resources}
          accountMasked={accountMasked}
          environment={environment}
          active={active}
          foregroundSignal={foregroundSignal}
        />
      )
    case 'account-builder':
      return (
        <AccountBuilderScreen
          auth={auth}
          resources={resources}
          accountMasked={accountMasked}
          environment={environment}
          active={active}
          onNotConnected={handleNotConnected}
          foregroundSignal={foregroundSignal}
          setBackOverride={setBackOverride}
        />
      )
    case 'security':
      return <SecurityScreen accountMasked={accountMasked} environment={environment} />
    case 'help':
      return <HelpScreen accountMasked={accountMasked} environment={environment} onOpen={onOpen} />
    default:
      return null
  }
}
