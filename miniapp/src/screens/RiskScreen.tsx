import { useCallback, useEffect, useRef, useState } from 'react'
import { api, type AuthContext } from '../api'
import { CheckCircleIcon, InfoCircleIcon } from '../components/icons'
import { RiskRuler } from '../components/RiskRuler'
import { ErrorBox, ScreenFrame } from '../components/ui'
import { describeError } from '../errors'
import { formatDateTime, formatUsdt } from '../format'
import type { MiniAppResources } from '../resources'
import { enumerateRiskSteps, formatRiskPercent, isRiskAllowed, isRiskDirty, nearestRiskStep } from '../riskView'
import { hapticNotify } from '../telegram'
import type { RiskDTO } from '../types'
import { runAmbiguousMutation, useUnknownMutationResolver } from '../useMutation'
import { useResource, useResourceScreen, useScreenResources } from '../useResource'

const LOADING_SKELETONS = [{ height: 132, label: 'Загрузка настроек риска', role: 'status' }, { height: 64 }]

function initialRiskSelection(dto: RiskDTO): string {
  const grid = enumerateRiskSteps(dto)
  return grid.length > 0 && !isRiskAllowed(dto, dto.risk_percent)
    ? (nearestRiskStep(dto, dto.risk_percent) ?? dto.risk_percent)
    : dto.risk_percent
}

export function RiskScreen({
  auth, accountMasked, environment, active: screenActive = true,
  onSaved, onDirtyChange, resources: providedResources, foregroundSignal,
}: {
  auth: AuthContext; accountMasked?: string | null; environment?: string | null; active?: boolean
  onSaved?: () => void; onDirtyChange?: (dirty: boolean) => void
  resources?: MiniAppResources; foregroundSignal?: number
}) {
  const [selected, setSelected] = useState<string | null>(null)
  const selectedRef = useRef<string | null>(null)
  const [saving, setSaving] = useState(false)
  const [saveError, setSaveError] = useState<string | null>(null)
  const [toast, setToast] = useState<string | null>(null)
  const toastTimer = useRef<number | null>(null)
  const lastServerValueRef = useRef<string | null>(null)
  const resources = useScreenResources(providedResources, auth)
  const ownerState = resources.mutationState('risk')
  const { snapshot, live, transportStale, railOwnsOutage } = useResourceScreen({
    resources, key: 'risk', active: screenActive, strength: 'weak',
    forceStrong: ownerState === 'unknown', foregroundSignal,
  })
  const preview = useResource({ resources, key: 'riskPreview', active: screenActive, foregroundSignal })
  const dto = snapshot.data
  const busy = saving || ownerState !== null
  const leaveDirty = dto ? isRiskDirty(dto.risk_percent, selected ?? initialRiskSelection(dto)) : false

  useEffect(() => {
    onDirtyChange?.(leaveDirty && !busy)
    return () => onDirtyChange?.(false)
  }, [busy, leaveDirty, onDirtyChange])

  useEffect(() => {
    if (!dto) return
    const prevServer = lastServerValueRef.current
    const draft = selectedRef.current
    const clean = draft === null || (prevServer !== null && draft === prevServer)
    lastServerValueRef.current = dto.risk_percent
    if (!clean) return
    const next = initialRiskSelection(dto)
    selectedRef.current = next
    // oxlint-disable-next-line react/set-state-in-effect
    setSelected(next)
    setSaveError(null)
  }, [dto])

  const handleUnknownResolved = useCallback(() => {
    resources.invalidate(['dashboard', 'positions', 'status'])
    onSaved?.()
  }, [onSaved, resources])
  useUnknownMutationResolver({ resources, mutationKey: 'risk', snapshot, onResolved: handleUnknownResolved })
  useEffect(() => () => { if (toastTimer.current !== null) window.clearTimeout(toastTimer.current) }, [])

  const pick = useCallback((fraction: string) => {
    selectedRef.current = fraction
    setSelected(fraction)
    setSaveError(null)
  }, [])

  if (!dto) {
    return (
      <ScreenFrame
        title="Риск на Stop" accountMasked={accountMasked} environment={environment}
        loading={!snapshot.error} skeletons={LOADING_SKELETONS} error={snapshot.error}
      />
    )
  }

  const current = dto.risk_percent
  const active = selected ?? initialRiskSelection(dto)
  const steps = enumerateRiskSteps(dto)
  const legacy = steps.length > 0 && !isRiskAllowed(dto, current)
  const dirty = isRiskDirty(current, active)
  const allowed = steps.includes(active) && isRiskAllowed(dto, active)
  const canSave = dirty && allowed && !busy && !transportStale
  const previewData = preview.snapshot.data
  const previewUnhealthy = preview.snapshot.error !== null || live.health === 'stale'
  const previewStep = previewData?.available_usdt != null
    ? previewData.steps.find((s) => !isRiskDirty(s.risk_percent, active))
    : undefined

  const save = async () => {
    const fraction = selectedRef.current ?? selected
    if (fraction === null || !isRiskAllowed(dto, fraction)) return
    setSaving(true)
    setSaveError(null)
    try {
      const outcome = await runAmbiguousMutation({
        resources, mutationKey: 'risk', resourceKey: 'risk', unknownReason: 'risk',
        mutate: () => api.setRiskPercent(auth, fraction),
        isVerified: (c) => c.risk_percent === fraction,
        publishVerified: true, invalidateOnSuccess: ['dashboard', 'positions', 'status'],
      })
      if (outcome.status === 'confirmed' || outcome.status === 'verified') {
        setSelected(outcome.data.risk_percent)
        selectedRef.current = outcome.data.risk_percent
        setToast(`Сохранено · ${formatRiskPercent(outcome.data.risk_percent)}`)
        if (toastTimer.current !== null) window.clearTimeout(toastTimer.current)
        toastTimer.current = window.setTimeout(() => setToast(null), 2200)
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

  const notices: Array<{ key: string; text: string; role?: 'status' }> = [
    ...(transportStale && !railOwnsOutage ? [{ key: 'stale', role: 'status' as const, text: 'Показано последнее подтверждённое значение. Данные требуют проверки перед сохранением.' }] : []),
    ...(legacy ? [{ key: 'legacy', text: `Сохранено ${formatRiskPercent(current)} — такое значение больше недоступно. Выберите ближайшее на шкале и нажмите Сохранить.` }] : []),
    ...(dirty && !allowed && !legacy ? [{ key: 'changed', role: 'status' as const, text: 'Параметры риска изменились на сервере. Выберите доступное значение заново перед сохранением.' }] : []),
  ]

  return (
    <ScreenFrame title="Риск на Stop" accountMasked={accountMasked} environment={environment}>
      <div className="lede tone-muted">Допустимый убыток от доступного баланса, если сработает Stop</div>
      {saveError && <ErrorBox title={describeError(saveError).title} hint="Настройка не изменилась — показано последнее подтверждённое значение." />}
      {notices.map((n) => <div key={n.key} className="info-box risk-legacy-note" role={n.role}>{n.text}</div>)}
      <section className="panel risk-current" aria-label={dirty ? `Новое значение: ${formatRiskPercent(active)}` : `Текущее значение: ${formatRiskPercent(current)}`}>
        <div className="risk-current-label">{dirty ? 'Новое значение' : 'Текущее значение'}</div>
        <div className="risk-current-value num">{formatRiskPercent(dirty ? active : current)}</div>
        {steps.length === 0 ? (
          <div className="risk-ruler-fallback">
            <ErrorBox title="Шкала недоступна" hint="Сервер вернул пустую шкалу риска. Данные обновятся автоматически." />
          </div>
        ) : <RiskRuler steps={steps} active={active} onPick={pick} disabled={busy} />}
        <div className="risk-dirty-line num">
          <span>Сейчас {formatRiskPercent(current)}</span>
          {dirty && <span>После {formatRiskPercent(active)}</span>}
        </div>
      </section>
      <section className="panel risk-demo">
        <h2 className="h2">Что это значит</h2>
        {previewData?.available_usdt != null && previewStep ? (
          <>
            <p className="lede">При доступных {formatUsdt(previewData.available_usdt)} расчётный бюджет на сделку — около {formatUsdt(previewStep.budget_usdt)}.</p>
            <p className="freshness">{previewData.freshness !== 'fresh' || previewUnhealthy ? 'Пример по последнему снимку' : 'Снимок'}: {formatDateTime(previewData.snapshot_captured_at)}</p>
          </>
        ) : <p className="lede">Денежный пример появится, когда баланс обновится.</p>}
        <p className="footer-note">Это бюджет расчёта объёма, а не гарантированный предел убытка: цена исполнения стопа и доступная сумма могут измениться.</p>
        <p className="footer-note">Новое значение используется в последующих расчётах. При проверке открытой позиции её объём может быть сокращён.</p>
      </section>
      <div className="info-box risk-leverage-note">
        <InfoCircleIcon /><span>Плечо назначается автоматически для каждого актива.</span>
      </div>
      <div className="btn-stack">
        <button type="button" className="btn btn-primary num" disabled={!canSave} aria-busy={busy} onClick={() => void save()}>
          {busy ? 'Сохранение…' : `Сохранить ${formatRiskPercent(active)}`}
        </button>
      </div>
      <span data-risk-saving={String(busy)} hidden />
      {toast && <div className="risk-toast" role="status"><CheckCircleIcon /><span className="num">{toast}</span></div>}
    </ScreenFrame>
  )
}
