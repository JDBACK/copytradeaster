import { useCallback, useEffect, useRef } from 'react'
import type { AuthContext } from '../api'
import { CheckMarkIcon } from '../components/icons'
import { Row, ScreenFrame } from '../components/ui'
import { formatTime } from '../format'
import type { MiniAppResources } from '../resources'
import {
  asterRowValue, copyRowValue, formatAge, lastCheckRowValue, needsPermissionReproof,
  overallValue, permissionsRowValue, positionsRowValue, reasonCopy, remediationOf,
  statusTrust, systemRowValue, TRANSPORT_STALE_WARNING,
} from '../systemStatus'
import { closeMiniApp, hapticImpact } from '../telegram'
import type { StatusDTO } from '../types'
import { useAgeSeconds } from '../useAge'
import { useResourceScreen, useScreenResources } from '../useResource'

const LOADING_SKELETONS = [{ height: 148, label: 'Загрузка статуса' }, { height: 64, label: 'Загрузка проверки' }, { height: 264 }]

export function SystemStatusScreen({
  auth, accountMasked, environment, active = true, resources: providedResources, foregroundSignal,
}: {
  auth: AuthContext; accountMasked?: string | null; environment?: string | null
  active?: boolean; resources?: MiniAppResources; foregroundSignal?: number
}) {
  const resources = useScreenResources(providedResources, auth)
  const { snapshot, refresh, transportStale, railOwnsOutage } = useResourceScreen({
    resources, key: 'status', active, foregroundSignal,
  })
  const dto = snapshot.data
  const permissionsUnproven = dto !== null && needsPermissionReproof(dto)
  const autoChecked = useRef(false)

  useEffect(() => {
    if (!permissionsUnproven || autoChecked.current) return
    autoChecked.current = true
    void refresh('strong').catch(() => {})
  }, [permissionsUnproven, refresh])

  const openBot = useCallback(() => { hapticImpact('light'); closeMiniApp() }, [])

  if (!dto) {
    return (
      <ScreenFrame
        title="Статус системы" accountMasked={accountMasked} environment={environment}
        loading={!snapshot.error} skeletons={LOADING_SKELETONS} error={snapshot.error}
      />
    )
  }

  return (
    <SystemStatusView
      dto={dto} transportStale={transportStale} outageNote={transportStale && !railOwnsOutage}
      accountMasked={accountMasked} environment={environment} onOpenBot={openBot} receivedAt={snapshot.receivedAt}
    />
  )
}

export function SystemStatusView({
  dto, transportStale, outageNote = transportStale, accountMasked, environment, onOpenBot, receivedAt = 0,
}: {
  dto: StatusDTO; transportStale: boolean; outageNote?: boolean
  accountMasked?: string | null; environment?: string | null; onOpenBot: () => void; receivedAt?: number
}) {
  const ageSeconds = useAgeSeconds(dto.age_seconds ?? null, receivedAt)
  const overall = transportStale ? { label: 'Данные устарели', tone: 'warning' as const } : overallValue(dto.state)
  const remediation = remediationOf(dto.remediation)
  const amberNote = outageNote
    ? TRANSPORT_STALE_WARNING
    : dto.state === 'ready'
      ? null
      : (reasonCopy(dto.reason) ?? `Последняя проверка: ${formatTime(dto.last_check_at)} · ${formatAge(ageSeconds)}`)

  const rows = [
    ['Система', systemRowValue(dto.system_state)],
    ['Копирование', copyRowValue(dto.copy_state)],
    ['Aster', asterRowValue(dto.aster_state)],
    ['Разрешения', permissionsRowValue(dto.permissions_state)],
    ['Позиции', positionsRowValue(dto.positions_count ?? null)],
    ['Последняя проверка', lastCheckRowValue(dto.last_check_at ?? null, ageSeconds)],
  ] as const

  return (
    <ScreenFrame title="Статус системы" accountMasked={dto.account_masked ?? accountMasked ?? null} environment={environment}>
      <section className="panel state-card" aria-label={`Состояние: ${overall.label}`}>
        <div className={`status-text tone-${overall.tone}`}>{overall.label}</div>
        <div className="freshness">
          <span className={`dot ${overall.tone === 'muted' ? '' : overall.tone}`} aria-hidden />
          Проверка: {formatTime(dto.last_check_at)} · {formatAge(ageSeconds)}
        </div>
      </section>
      <section className="panel rail trust-strip" aria-label="Статус подключения">
        <ol style={{ display: 'contents', listStyle: 'none', padding: 0, margin: 0 }}>
          {statusTrust(dto).map((item) => (
            <li key={item.key} className={`rail-step${item.done ? ' done' : ''}`} aria-label={`${item.label}: ${item.done ? 'проверено' : 'не проверено'}`}>
              <div className="rail-circle">{item.done ? <CheckMarkIcon /> : <span className="trust-pending" aria-hidden />}</div>
              <div className="rail-label" aria-hidden="true">{item.label}</div>
            </li>
          ))}
        </ol>
      </section>
      <section className="panel" aria-label="Диагностика">
        {rows.map(([label, val]) => <Row key={label} label={label} value={val.label} valueClass={`tone-${val.tone}`} />)}
      </section>
      {amberNote && <div className="stale-note" role="status">{amberNote}</div>}
      <div className="btn-stack">
        {remediation === 'open_bot' && <button type="button" className="btn btn-primary" onClick={onOpenBot}>Открыть бота</button>}
      </div>
    </ScreenFrame>
  )
}
