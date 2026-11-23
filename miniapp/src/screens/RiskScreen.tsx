/** Risk on Stop screen (nested, P2.4, snap-strip redesign). */

import { useCallback, useEffect, useRef, useState } from 'react'
import { api, type AuthContext } from '../api'
import { RiskRuler } from '../components/RiskRuler'
import { AccountBrand, ErrorBox } from '../components/ui'
import { formatUsdt, formatDateTime } from '../format'
import { describeError } from '../errors'
import {
  enumerateRiskSteps,
  formatRiskPercent,
  isRiskAllowed,
  isRiskDirty,
  nearestRiskStep,
} from '../riskView'
import type { RiskDTO } from '../types'
import { hapticNotify } from '../telegram'
import { railSpeaks } from '../live'
import { MiniAppResources } from '../resources'
import { useLiveSnapshot, useResource, useScreenResources } from '../useResource'
import {
  runAmbiguousMutation,
  strengthForMutation,
  useUnknownMutationResolver,
} from '../useMutation'

type LoadState =
  | { kind: 'loading' }
  | { kind: 'ready'; dto: RiskDTO }
  | { kind: 'error'; code: string }

export function RiskScreen({
  auth,
  accountMasked,
  environment,
  active: screenActive = true,
  onSaved,
  onDirtyChange,
  resources: providedResources,
  foregroundSignal,
}: {
  auth: AuthContext
  accountMasked?: string | null
  environment?: string | null
  active?: boolean
  /** Fired after a successful save so the shell can stale dependent tabs. */
  onSaved?: () => void
  onDirtyChange?: (dirty: boolean) => void
  resources?: MiniAppResources
  foregroundSignal?: number
}) {
  const [selected, setSelected] = useState<string | null>(null)
  const selectedRef = useRef<string | null>(null)
  const [saving, setSaving] = useState(false)
  const [saveError, setSaveError] = useState<string | null>(null)
  const [toast, setToast] = useState<string | null>(null)
  const toastTimer = useRef<number | null>(null)
  const resources = useScreenResources(providedResources, auth)
  const liveSnapshot = useLiveSnapshot(resources)
  const ownerMutationState = resources.mutationState('risk')
  const resource = useResource({
    resources,
    key: 'risk',
    active: screenActive,
    strength: strengthForMutation('weak', ownerMutationState === 'unknown'),
    foregroundSignal,
  })
  const preview = useResource({ resources, key: 'riskPreview', active: screenActive, foregroundSignal })
  const previewUnhealthy =
    preview.snapshot.error !== null || liveSnapshot.health === 'stale'
  const resourceDto = resource.snapshot.data
  const lastServerValueRef = useRef<string | null>(null)
  const ownerSaving = ownerMutationState !== null
  const busy = saving || ownerSaving
  const transportUnhealthy =
    resource.snapshot.error !== null || liveSnapshot.health === 'stale'
  const transportStale = resourceDto !== null && transportUnhealthy
  const railOwnsOutage = railSpeaks(liveSnapshot, resourceDto !== null)
  const load: LoadState = resourceDto
    ? { kind: 'ready', dto: resourceDto }
    : resource.snapshot.error
      ? { kind: 'error', code: resource.snapshot.error }
      : { kind: 'loading' }
  const leaveDirty = resourceDto
    ? isRiskDirty(resourceDto.risk_percent, selected ?? initialRiskSelection(resourceDto))
    : false

  useEffect(() => {
    onDirtyChange?.(leaveDirty && !busy)
    return () => onDirtyChange?.(false)
  }, [busy, leaveDirty, onDirtyChange])

  useEffect(() => {
    if (!resourceDto) return
    const previousServer = lastServerValueRef.current
    const currentDraft = selectedRef.current
    const draftWasClean = currentDraft === null || (previousServer !== null && currentDraft === previousServer)
    lastServerValueRef.current = resourceDto.risk_percent
    if (!draftWasClean) return
    const next = initialRiskSelection(resourceDto)
    selectedRef.current = next
    // oxlint-disable-next-line react/set-state-in-effect
    setSelected(next)
    setSaveError(null)
  }, [resourceDto])

  const handleUnknownResolved = useCallback(() => {
    resources.invalidate(['dashboard', 'positions', 'status'])
    onSaved?.()
  }, [onSaved, resources])

  useUnknownMutationResolver({
    resources,
    mutationKey: 'risk',
    snapshot: resource.snapshot,
    onResolved: handleUnknownResolved,
  })

  useEffect(
    () => () => {
      if (toastTimer.current !== null) window.clearTimeout(toastTimer.current)
    },
    [],
  )

  const flashToast = (text: string) => {
    setToast(text)
    if (toastTimer.current !== null) window.clearTimeout(toastTimer.current)
    toastTimer.current = window.setTimeout(() => setToast(null), 2200)
  }

  const pick = useCallback((fraction: string) => {
    selectedRef.current = fraction
    setSelected(fraction)
    setSaveError(null)
  }, [])

  const brand = <AccountBrand accountMasked={accountMasked} environment={environment} />

  if (load.kind === 'loading') {
    return (
      <div className="screen">
        {brand}
        <h1 className="h1" style={{ marginTop: 4 }}>
          Риск на Stop
        </h1>
        <div className="skeleton" style={{ minHeight: 132 }} role="status" aria-label="Загрузка настроек риска" />
        <div className="skeleton" style={{ minHeight: 64 }} />
      </div>
    )
  }

  if (load.kind === 'error') {
    const copy = describeError(load.code)
    return (
      <div className="screen">
        {brand}
        <h1 className="h1" style={{ marginTop: 4 }}>
          Риск на Stop
        </h1>
        <ErrorBox title={copy.title} hint={copy.hint} />
      </div>
    )
  }

  const dto = load.dto
  const current = dto.risk_percent
  const active = selected ?? initialRiskSelection(dto)
  const steps = enumerateRiskSteps(dto)
  const legacy = steps.length > 0 && !isRiskAllowed(dto, current)
  const dirty = isRiskDirty(current, active)
  const allowed = steps.includes(active) && isRiskAllowed(dto, active)
  const canSave = dirty && allowed && !busy && !transportStale
  const previewData = preview.snapshot.data
  const previewStep =
    previewData?.available_usdt != null
      ? previewData.steps.find((step) => !isRiskDirty(step.risk_percent, active))
      : undefined

  const save = async () => {
    const fraction = selectedRef.current ?? selected
    if (fraction === null || !isRiskAllowed(dto, fraction)) return
    setSaving(true)
    setSaveError(null)
    try {
      const outcome = await runAmbiguousMutation({
        resources,
        mutationKey: 'risk',
        resourceKey: 'risk',
        unknownReason: 'risk',
        mutate: () => api.setRiskPercent(auth, fraction),
        isVerified: (currentDto) => currentDto.risk_percent === fraction,
        publishVerified: true,
        invalidateOnSuccess: ['dashboard', 'positions', 'status'],
      })
      if (outcome.status === 'confirmed' || outcome.status === 'verified') {
        setSelected(outcome.data.risk_percent)
        selectedRef.current = outcome.data.risk_percent
        flashToast(`Сохранено · ${formatRiskPercent(outcome.data.risk_percent)}`)
        hapticNotify('success')
        onSaved?.()
      } else if (outcome.status === 'failed') {
        setSaveError(outcome.code)
        hapticNotify('error')
      }
    } finally {
      setSaving(false)
    }
  }

  return (
    <div className="screen">
      {brand}
      <h1 className="h1" style={{ marginTop: 4 }}>
        Риск на Stop
      </h1>
      <div className="lede tone-muted">
        Допустимый убыток от доступного баланса, если сработает Stop
      </div>

      {saveError && (
        <ErrorBox
          title={describeError(saveError).title}
          hint="Настройка не изменилась — показано последнее подтверждённое значение."
        />
      )}

      {transportStale && !railOwnsOutage && (
        <div className="info-box risk-legacy-note" role="status">
          Показано последнее подтверждённое значение. Данные требуют проверки перед сохранением.
        </div>
      )}

      {legacy && (
        <div className="info-box risk-legacy-note">
          <span>
            Сохранено {formatRiskPercent(current)} — такое значение больше недоступно. Выберите
            ближайшее на шкале и нажмите Сохранить.
          </span>
        </div>
      )}

      {dirty && !allowed && !legacy && (
        <div className="info-box risk-legacy-note" role="status">
          Параметры риска изменились на сервере. Выберите доступное значение заново перед сохранением.
        </div>
      )}

      <section
        className="panel risk-current"
        aria-label={
          dirty
            ? `Новое значение: ${formatRiskPercent(active)}`
            : `Текущее значение: ${formatRiskPercent(current)}`
        }
      >
        <div className="risk-current-label">{dirty ? 'Новое значение' : 'Текущее значение'}</div>
        <div className="risk-current-value num">
          {formatRiskPercent(dirty ? active : current)}
        </div>
        {steps.length === 0 ? (
          <div className="risk-ruler-fallback">
            <ErrorBox title="Шкала недоступна" hint="Сервер вернул пустую шкалу риска. Данные обновятся автоматически." />
          </div>
        ) : (
          <RiskRuler steps={steps} active={active} onPick={pick} disabled={busy} />
        )}
        <div className="risk-dirty-line num">
          <span>Сейчас {formatRiskPercent(current)}</span>
          {dirty && <span>После {formatRiskPercent(active)}</span>}
        </div>
      </section>

      <section className="panel risk-demo">
        <h2 className="h2">Что это значит</h2>
        {previewData?.available_usdt != null && previewStep ? <>
          <p className="lede">При доступных {formatUsdt(previewData.available_usdt)} расчётный бюджет на сделку — около {formatUsdt(previewStep.budget_usdt)}.</p>
          <p className="freshness">{previewData.freshness !== 'fresh' || previewUnhealthy ? 'Пример по последнему снимку' : 'Снимок'}: {formatDateTime(previewData.snapshot_captured_at)}</p>
        </> : <p className="lede">Денежный пример появится, когда баланс обновится.</p>}
        <p className="footer-note">Это бюджет расчёта объёма, а не гарантированный предел убытка: цена исполнения стопа и доступная сумма могут измениться.</p>
        <p className="footer-note">Новое значение используется в последующих расчётах. При проверке открытой позиции её объём может быть сокращён.</p>
      </section>

      <div className="info-box risk-leverage-note">
        <svg width="16" height="16" viewBox="0 0 24 24" fill="none" aria-hidden>
          <circle cx="12" cy="12" r="8.6" stroke="currentColor" strokeWidth="1.6" />
          <path d="M12 11v5M12 7.6h.01" stroke="currentColor" strokeWidth="1.8" strokeLinecap="round" />
        </svg>
        <span>Плечо назначается автоматически для каждого актива.</span>
      </div>

      <div className="btn-stack">
        <button
          type="button"
          className="btn btn-primary num"
          disabled={!canSave}
          aria-busy={busy}
          onClick={() => void save()}
        >
          {busy ? 'Сохранение…' : `Сохранить ${formatRiskPercent(active)}`}
        </button>
      </div>

      <span data-risk-saving={String(busy)} hidden />

      {toast && (
        <div className="risk-toast" role="status">
          <svg width="16" height="16" viewBox="0 0 24 24" fill="none" aria-hidden>
            <circle cx="12" cy="12" r="8.6" stroke="currentColor" strokeWidth="1.8" />
            <path
              d="m8.4 12.4 2.5 2.5 4.7-5.3"
              stroke="currentColor"
              strokeWidth="1.8"
              strokeLinecap="round"
              strokeLinejoin="round"
            />
          </svg>
          <span className="num">{toast}</span>
        </div>
      )}
    </div>
  )
}

function initialRiskSelection(dto: RiskDTO): string {
  const grid = enumerateRiskSteps(dto)
  return grid.length > 0 && !isRiskAllowed(dto, dto.risk_percent)
    ? (nearestRiskStep(dto, dto.risk_percent) ?? dto.risk_percent)
    : dto.risk_percent
}
