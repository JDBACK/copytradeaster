/** Settings root (эталон 06-settings, Stage 3 part 2 P2.3–P2.4).
 *
 * A capability list with sections, not a card grid.  Rows that navigate
 * (Risk, Notifications, Status, Account+Builder, Security, Help) get a chevron;
 * the static Environment row stays read-only. */

import { Fragment, useCallback, useEffect, useMemo, type ReactNode } from 'react'
import type { AuthContext } from '../api'
import { formatPercent } from '../format'
import type { NestedScreen } from '../navigation'
import { notificationsValue, systemStatusValue, type SettingsTone } from '../settingsView'
import { hapticImpact } from '../telegram'
import type { DashboardDTO } from '../types'
import { AccountBrand, ErrorBox } from '../components/ui'
import {
  BellIcon,
  Chevron,
  GlobeIcon,
  HelpIcon,
  PulseIcon,
  RiskIcon,
  ShieldIcon,
  UserIcon,
} from '../components/icons'
import { describeError } from '../errors'
import { HOME_REVALIDATE_MS, MiniAppResources } from '../resources'
import { createSettingsPrefetch, type SettingsPrefetchKey } from '../settingsPrefetch'
import { useResource, useScreenResources, useTransportStale } from '../useResource'

type LoadState =
  | { kind: 'loading' }
  | { kind: 'ready'; dashboard: DashboardDTO }
  | { kind: 'error'; code: string }

const SETTINGS_RESOURCE_KEY: Partial<Record<NestedScreen['kind'], SettingsPrefetchKey>> = {
  risk: 'risk',
  notifications: 'notifications',
  'system-status': 'status',
  'account-builder': 'accountBuilder',
}

interface SettingsRowSpec {
  icon: ReactNode
  label: string
  value: string
  valueTone?: SettingsTone
  target?: NestedScreen
}

export function SettingsScreen({
  auth,
  accountMasked,
  onOpen,
  onNotConnected,
  active = true,
  warm = true,
  resources: providedResources,
  foregroundSignal,
  environment,
}: {
  auth: AuthContext
  environment?: string | null
  accountMasked?: string | null
  onOpen: (screen: NestedScreen) => void
  onNotConnected: () => void
  active?: boolean
  /** Gate for the first fetch: shell warmup or the user's first tap. */
  warm?: boolean
  resources?: MiniAppResources
  foregroundSignal?: number
}) {
  const resources = useScreenResources(providedResources, auth)
  const resource = useResource({
    resources,
    key: 'dashboard',
    enabled: warm || active,
    active,
    ttlMs: HOME_REVALIDATE_MS,
    strength: 'weak',
    foregroundSignal,
  })
  const prefetch = useMemo(() => createSettingsPrefetch(resources), [resources])
  const dashboard = resource.snapshot.data
  const transportUnhealthy = useTransportStale(resources, resource.snapshot.error)
  const transportStale = dashboard !== null && transportUnhealthy
  const load: LoadState = dashboard
    ? { kind: 'ready', dashboard }
    : resource.snapshot.error
      ? { kind: 'error', code: resource.snapshot.error }
      : { kind: 'loading' }

  useEffect(() => {
    if (dashboard?.copy_state === 'empty') onNotConnected()
  }, [dashboard, onNotConnected])

  useEffect(() => {
    if (active && dashboard) prefetch.start()
    else prefetch.stop()
    return () => prefetch.stop()
  }, [active, dashboard, prefetch])

  const openNested = useCallback(
    (screen: NestedScreen) => {
      const key = SETTINGS_RESOURCE_KEY[screen.kind]
      if (key) prefetch.prioritize(key)
      onOpen(screen)
    },
    [onOpen, prefetch],
  )

  if (load.kind === 'loading') {
    return (
      <div className="screen">
        <AccountBrand accountMasked={accountMasked} environment={environment} />
        <h1 className="h1" style={{ marginTop: 4 }}>
          Настройки
        </h1>
        <div className="skeleton" style={{ minHeight: 92 }} aria-label="Загрузка настроек" />
        <div className="skeleton" style={{ minHeight: 220 }} />
      </div>
    )
  }

  if (load.kind === 'error') {
    const copy = describeError(load.code)
    return (
      <div className="screen">
        <AccountBrand accountMasked={accountMasked} environment={environment} />
        <h1 className="h1" style={{ marginTop: 4 }}>
          Настройки
        </h1>
        <ErrorBox title={copy.title} hint={copy.hint} />
      </div>
    )
  }

  return (
    <SettingsView
      dashboard={load.dashboard}
      accountMasked={accountMasked}
      onOpen={openNested}
      transportStale={transportStale}
      environment={environment}
    />
  )
}

/** Presentational settings list over an authoritative dashboard snapshot. */
export function SettingsView({
  dashboard,
  accountMasked,
  onOpen,
  transportStale = false,
  environment,
}: {
  dashboard: DashboardDTO
  accountMasked?: string | null
  onOpen: (screen: NestedScreen) => void
  transportStale?: boolean
  environment?: string | null
}) {
  const status = systemStatusValue(
    transportStale ? 'stale' : dashboard.system_state,
    dashboard.snapshot_captured_at,
  )
  const notif = notificationsValue(dashboard.notification_enabled)
  const account = dashboard.account_masked ?? accountMasked ?? null

  const open = useCallback(
    (screen: NestedScreen) => {
      hapticImpact('light')
      onOpen(screen)
    },
    [onOpen],
  )

  const sections: { label: string; rows: SettingsRowSpec[] }[] = [
    {
      label: 'Настройки копирования',
      rows: [
        {
          icon: <RiskIcon />,
          label: 'Риск на сделку',
          value: `${formatPercent(dashboard.risk_percent)} · по стопу`,
          target: { kind: 'risk' },
        },
        {
          icon: <BellIcon />,
          label: 'Уведомления в Telegram',
          value: notif.label,
          valueTone: notif.tone,
          target: { kind: 'notifications' },
        },
        {
          icon: <PulseIcon />,
          label: 'Статус подключения',
          value: status.label,
          valueTone: status.tone,
          target: { kind: 'system-status' },
        },
      ],
    },
    {
      label: 'Подключение и безопасность',
      rows: [
        {
          icon: <UserIcon />,
          label: 'Подключение Aster',
          value: account ?? 'Подключено',
          valueTone: 'muted',
          target: { kind: 'account-builder' },
        },
        {
          icon: <ShieldIcon />,
          label: 'Безопасность',
          value: 'Как защищён аккаунт',
          target: { kind: 'security' },
        },
      ],
    },
    {
      label: 'Поддержка',
      rows: [
        {
          icon: <HelpIcon />,
          label: 'Помощь',
          value: 'Как работает копирование',
          target: { kind: 'help' },
        },
        {
          icon: <GlobeIcon />,
          label: 'Среда',
          value: environment ? `Aster ${environment}` : 'Не определена',
          valueTone: 'muted',
        },
      ],
    },
  ]

  return (
    <div className="screen">
      <AccountBrand accountMasked={account} environment={environment} />
      <h1 className="h1" style={{ marginTop: 4 }}>
        Настройки
      </h1>
      {sections.map((section) => (
        <Fragment key={section.label}>
          <div className="settings-section-label">
            <span>{section.label}</span>
            <span className="settings-section-rule" aria-hidden />
          </div>
          <div className="settings-list">
            {section.rows.map((row) => (
              <SettingsRow
                key={row.label}
                icon={row.icon}
                label={row.label}
                value={row.value}
                valueTone={row.valueTone}
                onClick={row.target ? () => open(row.target!) : undefined}
              />
            ))}
          </div>
        </Fragment>
      ))}
    </div>
  )
}

function SettingsRow({
  icon,
  label,
  value,
  valueTone,
  onClick,
}: {
  icon: ReactNode
  label: string
  value: string
  valueTone?: SettingsTone
  onClick?: () => void
}) {
  const body = (
    <>
      <span className="settings-row-icon" aria-hidden>
        {icon}
      </span>
      <span className="settings-row-label">{label}</span>
      <span className={`settings-row-value num${valueTone ? ` tone-${valueTone}` : ''}`}>
        {value}
      </span>
      {onClick && <Chevron />}
    </>
  )
  if (!onClick) return <div className="settings-row">{body}</div>
  return (
    <button type="button" className="settings-row" onClick={onClick}>
      {body}
    </button>
  )
}
