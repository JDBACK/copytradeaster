/** Minimal Home (эталон 02-home-active, part-1 scope): состояние, риск,
 * открытые позиции, freshness и одна primary action — pause/resume. */

import { useCallback, useEffect, useRef, useState } from 'react'
import { api, ApiError, type AuthContext } from '../api'
import { describeError } from '../errors'
import { formatPercent, formatPnl, formatUsdt } from '../format'
import {
  resumeConfirmBody,
  RESUME_CONFIRM_TITLE,
  homeViewModel,
  snapshotLabel,
} from '../home'
import { hapticImpact, hapticNotify } from '../telegram'
import type { ConfirmationDTO, DashboardDTO } from '../types'
import { AccountBrand, ErrorBox, Sheet } from '../components/ui'
import type { NestedScreen, RootTab } from '../navigation'
import { HOME_REVALIDATE_MS, MiniAppResources } from '../resources'
import { useLiveSnapshot, useResource, useScreenResources } from '../useResource'
import { railSpeaks } from '../live'
import {
  runAmbiguousMutation,
  strengthForMutation,
  useUnknownMutationResolver,
} from '../useMutation'

export { HOME_REVALIDATE_MS } from '../resources'

type LoadState =
  | { kind: 'loading' }
  | { kind: 'ready'; dashboard: DashboardDTO }
  | { kind: 'error'; code: string }

export function HomeScreen({
  auth,
  onNotConnected,
  active = true,
  onReady,
  onMutated,
  resources: providedResources,
  foregroundSignal,
  environment,
  onOpen,
  onTab,
  setBackOverride,
}: {
  auth: AuthContext
  onNotConnected: () => void
  active?: boolean
  /** Fired once when the screen first reaches ready (drives shell warmup). */
  onReady?: () => void
  /** Fired after a successful pause/resume so the shell can stale dependents. */
  onMutated?: () => void
  resources?: MiniAppResources
  foregroundSignal?: number
  environment?: string | null
  onOpen?: (screen: NestedScreen) => void
  onTab?: (tab: RootTab) => void
  setBackOverride?: (handler: (() => boolean) | null) => void
}) {
  const [acting, setActing] = useState(false)
  const [error, setError] = useState<string | null>(null)
  const [pendingConfirmation, setPendingConfirmation] = useState<ConfirmationDTO | null>(null)
  const actingRef = useRef(false)
  const readyNotifiedRef = useRef(false)
  const resources = useScreenResources(providedResources, auth)
  const liveSnapshot = useLiveSnapshot(resources)
  const ownerMutationState = resources.mutationState('pause-resume')
  const ownerActing = ownerMutationState !== null
  const liveCacheReady = liveSnapshot.health === 'live'

  // P0-FE-LOCK: while pause/resume outcome is unknown, force strength='strong'
  // even on a healthy live WebSocket so uncertainty resolves automatically.
  const dashboardResource = useResource({
    resources,
    key: 'dashboard',
    active,
    ttlMs: HOME_REVALIDATE_MS,
    strength: strengthForMutation(liveCacheReady ? 'weak' : 'strong', ownerMutationState === 'unknown'),
    foregroundSignal,
  })
  const resourceDashboard = dashboardResource.snapshot.data
  const transportUnhealthy =
    dashboardResource.snapshot.error !== null || liveSnapshot.health === 'stale'
  const transportStale = resourceDashboard !== null && transportUnhealthy
  const railOwnsOutage = railSpeaks(liveSnapshot, resourceDashboard !== null)
  const load: LoadState = resourceDashboard
    ? { kind: 'ready', dashboard: resourceDashboard }
    : dashboardResource.snapshot.error
      ? { kind: 'error', code: dashboardResource.snapshot.error }
      : { kind: 'loading' }

  const handleUnknownResolved = useCallback(() => {
    resources.invalidate(['status'])
    onMutated?.()
  }, [onMutated, resources])

  useUnknownMutationResolver({
    resources,
    mutationKey: 'pause-resume',
    snapshot: dashboardResource.snapshot,
    onResolved: handleUnknownResolved,
  })

  useEffect(() => {
    if (resourceDashboard?.copy_state === 'empty') onNotConnected()
  }, [resourceDashboard, onNotConnected])

  useEffect(() => {
    if (resourceDashboard && resourceDashboard.copy_state !== 'empty' && !readyNotifiedRef.current) {
      readyNotifiedRef.current = true
      onReady?.()
    }
  }, [resourceDashboard, onReady])

  useEffect(() => {
    if (!active && pendingConfirmation !== null) {
      // oxlint-disable-next-line react/set-state-in-effect
      setPendingConfirmation(null)
    }
  }, [active, pendingConfirmation])

  // Wire the root Resume confirmation Sheet to Telegram BackButton.
  const closeResumeSheetFromBack = useCallback(() => {
    if (pendingConfirmation === null) return false
    if (!actingRef.current) setPendingConfirmation(null)
    return true
  }, [pendingConfirmation])

  useEffect(() => {
    if (!active) {
      setBackOverride?.(null)
      return
    }
    setBackOverride?.(pendingConfirmation ? closeResumeSheetFromBack : null)
    return () => setBackOverride?.(null)
  }, [active, closeResumeSheetFromBack, pendingConfirmation, setBackOverride])

  async function pause() {
    if (actingRef.current) return
    actingRef.current = true
    setActing(true)
    setError(null)
    try {
      const outcome = await runAmbiguousMutation({
        resources,
        mutationKey: 'pause-resume',
        resourceKey: 'dashboard',
        unknownReason: 'pause',
        mutate: () => api.pause(auth),
        isVerified: (current) => current.copy_state === 'paused',
        invalidateOnSuccess: ['positions', 'status'],
      })
      if (outcome.status === 'confirmed') {
        hapticImpact('medium')
        onMutated?.()
      } else if (outcome.status === 'verified') {
        hapticNotify('success')
        onMutated?.()
      } else if (outcome.status === 'failed') {
        hapticNotify('error')
        setError(outcome.code)
      }
    } finally {
      setActing(false)
      actingRef.current = false
    }
  }

  async function handleStartResume() {
    if (load.kind !== 'ready' || actingRef.current) return
    if (load.dashboard.system_state !== 'ready') {
      setError('stale_operation')
      return
    }
    actingRef.current = true
    setActing(true)
    setError(null)
    try {
      const pending = await api.beginConfirmation(auth, 'resume')
      setPendingConfirmation(pending)
    } catch (err) {
      if (resources.handleInvalidSessionError(err)) return
      hapticNotify('error')
      setError(err instanceof ApiError ? err.code : 'network_error')
    } finally {
      setActing(false)
      actingRef.current = false
    }
  }

  async function handleConfirmResume(confirmation: ConfirmationDTO) {
    if (actingRef.current) return
    actingRef.current = true
    setActing(true)
    setError(null)
    try {
      const outcome = await runAmbiguousMutation({
        resources,
        mutationKey: 'pause-resume',
        resourceKey: 'dashboard',
        unknownReason: 'resume',
        mutate: () => api.resume(auth, confirmation),
        isVerified: (current) => current.copy_state === 'active',
        invalidateOnSuccess: ['positions', 'status'],
      })
      setPendingConfirmation(null)
      if (outcome.status === 'confirmed' || outcome.status === 'verified') {
        hapticNotify('success')
        onMutated?.()
      } else if (outcome.status === 'failed') {
        hapticNotify('error')
        setError(outcome.code)
      }
    } finally {
      setActing(false)
      actingRef.current = false
    }
  }

  if (load.kind === 'loading') {
    return (
      <div className="screen">
        <AccountBrand environment={environment} />
        <div className="skeleton" style={{ minHeight: 200 }} aria-label="Загрузка состояния" />
        <div className="metric-grid">
          <div className="skeleton" style={{ minHeight: 84 }} />
          <div className="skeleton" style={{ minHeight: 84 }} />
        </div>
      </div>
    )
  }

  if (load.kind === 'error') {
    const copy = describeError(load.code)
    return (
      <div className="screen">
        <AccountBrand environment={environment} />
        <ErrorBox title={copy.title} hint={copy.hint} />
      </div>
    )
  }

  const dashboard = load.dashboard
  const view = homeViewModel(dashboard)
  const overview = dashboard.overview
  const pnl = formatPnl(overview?.unrealized_pnl_usdt)
  const stale = transportStale || overview?.freshness !== 'fresh'

  return (
    <div className="screen">
      <AccountBrand
        accountMasked={dashboard.account_masked}
        environment={environment}
        onAccountClick={dashboard.account_masked ? () => onOpen?.({ kind: 'account-builder' }) : undefined}
      />

      {error && <ErrorBox {...describeError(error)} />}
      {!error && dashboardResource.snapshot.error && !railOwnsOutage && (
        <ErrorBox {...describeError(dashboardResource.snapshot.error)} />
      )}

      <button type="button" className="summary-status" onClick={() => onOpen?.({ kind: 'system-status' })}>
        <span className={`dot ${stale ? 'warning' : view.tone === 'active' ? 'success' : 'warning'}`} aria-hidden />
        <span>{view.title}</span>
        <span className="summary-chevron" aria-hidden>›</span>
      </button>
      <section className="panel account-summary" aria-label="Сводка аккаунта">
        <h1 className="summary-label">PnL открытых позиций</h1>
        <button type="button" className={`summary-pnl num pnl-${pnl.tone}`} onClick={() => onTab?.('positions')}>
          {pnl.text}
        </button>
        <p className="freshness">По маркировочной цене{snapshotLabel(overview?.as_of) ? ` · обновлено ${snapshotLabel(overview?.as_of)}` : ''}</p>
        <button type="button" className="summary-row" onClick={() => onTab?.('positions')}><span>Открытые позиции</span><strong className="num">{overview?.open_count ?? '—'}</strong></button>
        <div className="summary-row"><span>Стоп подтверждён</span><strong>{`${overview?.protected_count ?? '—'} из ${overview?.open_count ?? '—'}`}</strong></div>
        <div className="summary-row"><span>Доступно для торговли</span><strong className="num">{formatUsdt(overview?.available_usdt)}</strong></div>
        <button type="button" className="summary-row" onClick={() => onOpen?.({ kind: 'risk' })}><span>Риск на сделку</span><strong className="num">{formatPercent(dashboard.risk_percent)}</strong></button>
      </section>
      {!overview && <p className="info-box">Получаем данные аккаунта</p>}
      {overview?.open_count === 0 && overview.freshness === 'fresh' && <p className="info-box">Нет открытых позиций. {dashboard.copy_state === 'active' ? 'Копирование включено. Открытые позиции появятся здесь.' : 'Новые входы на паузе.'}</p>}
      {overview?.open_count != null && overview.protected_count != null && overview.open_count > overview.protected_count && (
        <button type="button" className="position-warning" onClick={() => onOpen?.({ kind: 'trade-list', state: 'open', period: 'all', attention: true })}>
          У {overview.open_count - overview.protected_count} позиций стоп не подтверждён
        </button>
      )}

      {view.actionLabel === 'pause' && (
        <div className="btn-stack">
          <button type="button" className="btn btn-primary" disabled={acting || ownerActing} onClick={() => void pause()}>
            {acting ? (
              'Ставим на паузу…'
            ) : (
              <>
                <svg width="18" height="18" viewBox="0 0 24 24" fill="currentColor" aria-hidden>
                  <rect x="6" y="4" width="4" height="16" rx="1.5" />
                  <rect x="14" y="4" width="4" height="16" rx="1.5" />
                </svg>
                Поставить на паузу
              </>
            )}
          </button>
          <p className="footer-note">Пауза останавливает только новые входы — защита продолжит работать.</p>
        </div>
      )}

      {view.actionLabel === 'resume' && (
        <div className="btn-stack">
          <button
            type="button"
            className="btn btn-primary"
            disabled={acting || ownerActing || dashboard.system_state !== 'ready'}
            onClick={() => void handleStartResume()}
          >
            {acting ? (
              'Загрузка…'
            ) : (
              <>
                <svg width="18" height="18" viewBox="0 0 24 24" fill="currentColor" aria-hidden>
                  <path d="M7 5.5v13a1 1 0 0 0 1.5.86l11-6.5a1 1 0 0 0 0-1.72l-11-6.5A1 1 0 0 0 7 5.5Z" />
                </svg>
                Возобновить
              </>
            )}
          </button>
        </div>
      )}

      {pendingConfirmation && (
        <Sheet
          title={RESUME_CONFIRM_TITLE}
          body={resumeConfirmBody(pendingConfirmation.resume_context)}
          onClose={() => {
            if (!acting) setPendingConfirmation(null)
          }}
        >
          <button
            type="button"
            className="btn btn-primary"
            disabled={acting || ownerActing}
            onClick={() => void handleConfirmResume(pendingConfirmation)}
          >
            {acting ? 'Возобновляем…' : 'Подтвердить возобновление'}
          </button>
          <button
            type="button"
            className="btn btn-secondary"
            onClick={() => setPendingConfirmation(null)}
            disabled={acting || ownerActing}
          >
            Отмена
          </button>
        </Sheet>
      )}
    </div>
  )
}
