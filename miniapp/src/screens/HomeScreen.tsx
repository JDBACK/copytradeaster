import { useCallback, useEffect, useRef, useState } from 'react'
import { api, errorCodeOf, type AuthContext } from '../api'
import { PauseIcon, PlayIcon } from '../components/icons'
import { ErrorBox, ScreenFrame, Sheet } from '../components/ui'
import { describeError } from '../errors'
import { formatPercent, formatPnl, formatUsdt } from '../format'
import { homeViewModel, RESUME_CONFIRM_TITLE, resumeConfirmBody, snapshotLabel } from '../home'
import type { NestedScreen, RootTab } from '../navigation'
import { HOME_REVALIDATE_MS, type MiniAppResources } from '../resources'
import { hapticImpact, hapticNotify } from '../telegram'
import type { ConfirmationDTO, DashboardDTO } from '../types'
import { runAmbiguousMutation, useUnknownMutationResolver } from '../useMutation'
import { useResourceScreen, useScreenResources } from '../useResource'

export { HOME_REVALIDATE_MS } from '../resources'

export function HomeScreen({
  auth, onNotConnected, active = true, onReady, onMutated,
  resources: providedResources, foregroundSignal, environment, onOpen, onTab, setBackOverride,
}: {
  auth: AuthContext; onNotConnected: () => void; active?: boolean
  onReady?: () => void; onMutated?: () => void; resources?: MiniAppResources
  foregroundSignal?: number; environment?: string | null
  onOpen?: (screen: NestedScreen) => void; onTab?: (tab: RootTab) => void
  setBackOverride?: (handler: (() => boolean) | null) => void
}) {
  const [acting, setActing] = useState(false)
  const [error, setError] = useState<string | null>(null)
  const [pendingConfirmation, setPendingConfirmation] = useState<ConfirmationDTO | null>(null)
  const actingRef = useRef(false)
  const readyNotifiedRef = useRef(false)
  const resources = useScreenResources(providedResources, auth)
  const ownerState = resources.mutationState('pause-resume')
  const ownerActing = ownerState !== null
  const { snapshot, transportStale, railOwnsOutage } = useResourceScreen({
    resources, key: 'dashboard', active, ttlMs: HOME_REVALIDATE_MS,
    forceStrong: ownerState === 'unknown', foregroundSignal,
  })
  const dashboard = snapshot.data

  const handleUnknownResolved = useCallback(() => {
    resources.invalidate(['status'])
    onMutated?.()
  }, [onMutated, resources])
  useUnknownMutationResolver({ resources, mutationKey: 'pause-resume', snapshot, onResolved: handleUnknownResolved })

  useEffect(() => { if (dashboard?.copy_state === 'empty') onNotConnected() }, [dashboard, onNotConnected])
  useEffect(() => {
    if (dashboard && dashboard.copy_state !== 'empty' && !readyNotifiedRef.current) {
      readyNotifiedRef.current = true
      onReady?.()
    }
  }, [dashboard, onReady])
  useEffect(() => {
    // oxlint-disable-next-line react/set-state-in-effect
    if (!active && pendingConfirmation !== null) setPendingConfirmation(null)
  }, [active, pendingConfirmation])

  const closeResumeSheet = useCallback(() => {
    if (pendingConfirmation === null) return false
    if (!actingRef.current) setPendingConfirmation(null)
    return true
  }, [pendingConfirmation])
  useEffect(() => {
    setBackOverride?.(active && pendingConfirmation ? closeResumeSheet : null)
    return () => setBackOverride?.(null)
  }, [active, closeResumeSheet, pendingConfirmation, setBackOverride])

  async function runHomeAction(kind: 'pause' | 'resume', confirmation?: ConfirmationDTO) {
    if (actingRef.current) return
    actingRef.current = true
    setActing(true)
    setError(null)
    try {
      const outcome = await runAmbiguousMutation({
        resources, mutationKey: 'pause-resume', resourceKey: 'dashboard', unknownReason: kind,
        mutate: () => (kind === 'pause' ? api.pause(auth) : api.resume(auth, confirmation)),
        isVerified: (c: DashboardDTO) => c.copy_state === (kind === 'pause' ? 'paused' : 'active'),
        invalidateOnSuccess: ['positions', 'status'],
      })
      if (kind === 'resume') setPendingConfirmation(null)
      if (outcome.status === 'confirmed' || outcome.status === 'verified') {
        if (kind === 'pause' && outcome.status === 'confirmed') hapticImpact('medium')
        else hapticNotify('success')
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
    if (!dashboard || actingRef.current) return
    if (dashboard.system_state !== 'ready') { setError('stale_operation'); return }
    actingRef.current = true
    setActing(true)
    setError(null)
    try {
      setPendingConfirmation(await api.beginConfirmation(auth, 'resume'))
    } catch (err) {
      if (resources.handleInvalidSessionError(err)) return
      hapticNotify('error')
      setError(errorCodeOf(err))
    } finally {
      setActing(false)
      actingRef.current = false
    }
  }

  if (!dashboard) {
    return (
      <ScreenFrame environment={environment} error={snapshot.error}>
        <div className="skeleton" style={{ minHeight: 200 }} aria-label="Загрузка состояния" />
        <div className="metric-grid">
          <div className="skeleton" style={{ minHeight: 84 }} />
          <div className="skeleton" style={{ minHeight: 84 }} />
        </div>
      </ScreenFrame>
    )
  }

  const view = homeViewModel(dashboard)
  const overview = dashboard.overview
  const pnl = formatPnl(overview?.unrealized_pnl_usdt)
  const stale = transportStale || overview?.freshness !== 'fresh'

  return (
    <ScreenFrame
      accountMasked={dashboard.account_masked} environment={environment}
      onAccountClick={dashboard.account_masked ? () => onOpen?.({ kind: 'account-builder' }) : undefined}
    >
      {error && <ErrorBox {...describeError(error)} />}
      {!error && snapshot.error && !railOwnsOutage && <ErrorBox {...describeError(snapshot.error)} />}
      <button type="button" className="summary-status" onClick={() => onOpen?.({ kind: 'system-status' })}>
        <span className={`dot ${stale ? 'warning' : view.tone === 'active' ? 'success' : 'warning'}`} aria-hidden />
        <span>{view.title}</span>
        <span className="summary-chevron" aria-hidden>›</span>
      </button>
      <section className="panel account-summary" aria-label="Сводка аккаунта">
        <h1 className="summary-label">PnL открытых позиций</h1>
        <button type="button" className={`summary-pnl num pnl-${pnl.tone}`} onClick={() => onTab?.('positions')}>{pnl.text}</button>
        <p className="freshness">
          По маркировочной цене{snapshotLabel(overview?.as_of) ? ` · обновлено ${snapshotLabel(overview?.as_of)}` : ''}
        </p>
        <button type="button" className="summary-row" onClick={() => onTab?.('positions')}>
          <span>Открытые позиции</span><strong className="num">{overview?.open_count ?? '—'}</strong>
        </button>
        <div className="summary-row">
          <span>Стоп подтверждён</span><strong>{`${overview?.protected_count ?? '—'} из ${overview?.open_count ?? '—'}`}</strong>
        </div>
        <div className="summary-row">
          <span>Доступно для торговли</span><strong className="num">{formatUsdt(overview?.available_usdt)}</strong>
        </div>
        <button type="button" className="summary-row" onClick={() => onOpen?.({ kind: 'risk' })}>
          <span>Риск на сделку</span><strong className="num">{formatPercent(dashboard.risk_percent)}</strong>
        </button>
      </section>
      {!overview && <p className="info-box">Получаем данные аккаунта</p>}
      {overview?.open_count === 0 && overview.freshness === 'fresh' && (
        <p className="info-box">
          Нет открытых позиций. {dashboard.copy_state === 'active' ? 'Копирование включено. Открытые позиции появятся здесь.' : 'Новые входы на паузе.'}
        </p>
      )}
      {overview?.open_count != null && overview.protected_count != null && overview.open_count > overview.protected_count && (
        <button type="button" className="position-warning" onClick={() => onOpen?.({ kind: 'trade-list', state: 'open', period: 'all', attention: true })}>
          У {overview.open_count - overview.protected_count} позиций стоп не подтверждён
        </button>
      )}
      {view.actionLabel === 'pause' && (
        <div className="btn-stack">
          <button type="button" className="btn btn-primary" disabled={acting || ownerActing} onClick={() => void runHomeAction('pause')}>
            {acting ? 'Ставим на паузу…' : <><PauseIcon />Поставить на паузу</>}
          </button>
          <p className="footer-note">Пауза останавливает только новые входы — защита продолжит работать.</p>
        </div>
      )}
      {view.actionLabel === 'resume' && (
        <div className="btn-stack">
          <button type="button" className="btn btn-primary" disabled={acting || ownerActing || dashboard.system_state !== 'ready'} onClick={() => void handleStartResume()}>
            {acting ? 'Загрузка…' : <><PlayIcon />Возобновить</>}
          </button>
        </div>
      )}
      {pendingConfirmation && (
        <Sheet title={RESUME_CONFIRM_TITLE} body={resumeConfirmBody(pendingConfirmation.resume_context)} onClose={() => { if (!acting) setPendingConfirmation(null) }}>
          <button type="button" className="btn btn-primary" disabled={acting || ownerActing} onClick={() => void runHomeAction('resume', pendingConfirmation)}>
            {acting ? 'Возобновляем…' : 'Подтвердить возобновление'}
          </button>
          <button type="button" className="btn btn-secondary" onClick={() => setPendingConfirmation(null)} disabled={acting || ownerActing}>Отмена</button>
        </Sheet>
      )}
    </ScreenFrame>
  )
}
