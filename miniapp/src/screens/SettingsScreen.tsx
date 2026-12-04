import { Fragment, useCallback, useEffect, useMemo, type ReactNode } from 'react'
import type { AuthContext } from '../api'
import { BellIcon, Chevron, GlobeIcon, HelpIcon, PulseIcon, RiskIcon, ShieldIcon, UserIcon } from '../components/icons'
import { ScreenFrame } from '../components/ui'
import { formatPercent } from '../format'
import type { NestedScreen } from '../navigation'
import { HOME_REVALIDATE_MS, type MiniAppResources } from '../resources'
import { createSettingsPrefetch, type SettingsPrefetchKey } from '../settingsPrefetch'
import { notificationsValue, systemStatusValue, type SettingsTone } from '../settingsView'
import { hapticImpact } from '../telegram'
import type { DashboardDTO } from '../types'
import { useResourceScreen, useScreenResources } from '../useResource'

const SETTINGS_RESOURCE_KEY: Partial<Record<NestedScreen['kind'], SettingsPrefetchKey>> = {
  risk: 'risk', notifications: 'notifications', 'system-status': 'status', 'account-builder': 'accountBuilder',
}
const LOADING_SKELETONS = [{ height: 92, label: 'Загрузка настроек' }, { height: 220 }]

interface RowSpec { icon: ReactNode; label: string; value: string; valueTone?: SettingsTone; target?: NestedScreen }

export function SettingsScreen({
  auth, accountMasked, onOpen, onNotConnected, active = true, warm = true,
  resources: providedResources, foregroundSignal, environment,
}: {
  auth: AuthContext; environment?: string | null; accountMasked?: string | null
  onOpen: (screen: NestedScreen) => void; onNotConnected: () => void
  active?: boolean; warm?: boolean; resources?: MiniAppResources; foregroundSignal?: number
}) {
  const resources = useScreenResources(providedResources, auth)
  const { snapshot, transportStale } = useResourceScreen({
    resources, key: 'dashboard', enabled: warm || active, active,
    ttlMs: HOME_REVALIDATE_MS, strength: 'weak', foregroundSignal,
  })
  const prefetch = useMemo(() => createSettingsPrefetch(resources), [resources])
  const dashboard = snapshot.data

  useEffect(() => { if (dashboard?.copy_state === 'empty') onNotConnected() }, [dashboard, onNotConnected])
  useEffect(() => {
    if (active && dashboard) prefetch.start()
    else prefetch.stop()
    return () => prefetch.stop()
  }, [active, dashboard, prefetch])

  const openNested = useCallback((screen: NestedScreen) => {
    const key = SETTINGS_RESOURCE_KEY[screen.kind]
    if (key) prefetch.prioritize(key)
    onOpen(screen)
  }, [onOpen, prefetch])

  if (!dashboard) {
    return (
      <ScreenFrame
        title="Настройки" accountMasked={accountMasked} environment={environment}
        loading={!snapshot.error} skeletons={LOADING_SKELETONS} error={snapshot.error}
      />
    )
  }

  return <SettingsView dashboard={dashboard} accountMasked={accountMasked} onOpen={openNested} transportStale={transportStale} environment={environment} />
}

export function SettingsView({ dashboard, accountMasked, onOpen, transportStale = false, environment }: {
  dashboard: DashboardDTO; accountMasked?: string | null
  onOpen: (screen: NestedScreen) => void; transportStale?: boolean; environment?: string | null
}) {
  const status = systemStatusValue(transportStale ? 'stale' : dashboard.system_state, dashboard.snapshot_captured_at)
  const notif = notificationsValue(dashboard.notification_enabled)
  const account = dashboard.account_masked ?? accountMasked ?? null
  const open = useCallback((screen: NestedScreen) => { hapticImpact('light'); onOpen(screen) }, [onOpen])

  const sections: Array<[string, RowSpec[]]> = [
    ['Настройки копирования', [
      { icon: <RiskIcon />, label: 'Риск на сделку', value: `${formatPercent(dashboard.risk_percent)} · по стопу`, target: { kind: 'risk' } },
      { icon: <BellIcon />, label: 'Уведомления в Telegram', value: notif.label, valueTone: notif.tone, target: { kind: 'notifications' } },
      { icon: <PulseIcon />, label: 'Статус подключения', value: status.label, valueTone: status.tone, target: { kind: 'system-status' } },
    ]],
    ['Подключение и безопасность', [
      { icon: <UserIcon />, label: 'Подключение Aster', value: account ?? 'Подключено', valueTone: 'muted', target: { kind: 'account-builder' } },
      { icon: <ShieldIcon />, label: 'Безопасность', value: 'Как защищён аккаунт', target: { kind: 'security' } },
    ]],
    ['Поддержка', [
      { icon: <HelpIcon />, label: 'Помощь', value: 'Как работает копирование', target: { kind: 'help' } },
      { icon: <GlobeIcon />, label: 'Среда', value: environment ? `Aster ${environment}` : 'Не определена', valueTone: 'muted' },
    ]],
  ]

  return (
    <ScreenFrame title="Настройки" accountMasked={account} environment={environment}>
      {sections.map(([title, rows]) => (
        <Fragment key={title}>
          <div className="settings-section-label"><span>{title}</span><span className="settings-section-rule" aria-hidden /></div>
          <div className="settings-list">
            {rows.map((row) => <SettingsRow key={row.label} {...row} onClick={row.target ? () => open(row.target!) : undefined} />)}
          </div>
        </Fragment>
      ))}
    </ScreenFrame>
  )
}

function SettingsRow({ icon, label, value, valueTone, onClick }: {
  icon: ReactNode; label: string; value: string; valueTone?: SettingsTone; onClick?: () => void
}) {
  const body = (
    <>
      <span className="settings-row-icon" aria-hidden>{icon}</span>
      <span className="settings-row-label">{label}</span>
      <span className={`settings-row-value num${valueTone ? ` tone-${valueTone}` : ''}`}>{value}</span>
      {onClick && <Chevron />}
    </>
  )
  return onClick
    ? <button type="button" className="settings-row" onClick={onClick}>{body}</button>
    : <div className="settings-row">{body}</div>
}
