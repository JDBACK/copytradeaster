import { useCallback, useState } from 'react'
import { api, type AuthContext } from '../api'
import { failedCountTone } from '../statusTones'
import { hapticImpact, hapticNotify } from '../telegram'
import { ShieldIcon } from '../components/icons'
import { ErrorBox, Row, ScreenFrame } from '../components/ui'
import { describeError } from '../errors'
import { formatTime } from '../format'
import { MiniAppResources } from '../resources'
import { useResourceScreen, useScreenResources } from '../useResource'
import { runAmbiguousMutation, useUnknownMutationResolver } from '../useMutation'

export function NotificationsScreen({
  auth, accountMasked, environment, active = true, onSaved, resources: providedResources, foregroundSignal,
}: {
  auth: AuthContext; accountMasked?: string | null; environment?: string | null
  active?: boolean; onSaved?: () => void; resources?: MiniAppResources; foregroundSignal?: number
}) {
  const [saving, setSaving] = useState(false)
  const [saveError, setSaveError] = useState<string | null>(null)
  const resources = useScreenResources(providedResources, auth)
  const ownerMutationState = resources.mutationState('notifications')
  const { snapshot, transportStale, railOwnsOutage } = useResourceScreen({
    resources, key: 'notifications', active, strength: 'weak',
    forceStrong: ownerMutationState === 'unknown', foregroundSignal,
  })
  const dto = snapshot.data
  const ownerSaving = ownerMutationState !== null

  const handleUnknownResolved = useCallback(() => { resources.invalidate(['dashboard']) }, [resources])
  useUnknownMutationResolver({ resources, mutationKey: 'notifications', snapshot, onResolved: handleUnknownResolved })

  const save = useCallback(async (next: boolean) => {
    setSaving(true)
    setSaveError(null)
    try {
      const outcome = await runAmbiguousMutation({
        resources, mutationKey: 'notifications', resourceKey: 'notifications', unknownReason: 'notifications',
        mutate: () => api.setNotifications(auth, next),
        isVerified: (current) => current.enabled === next,
        publishVerified: true, invalidateOnSuccess: ['dashboard'],
      })
      if (outcome.status === 'confirmed' || outcome.status === 'verified') {
        hapticNotify('success')
        onSaved?.()
      } else if (outcome.status === 'failed') {
        setSaveError(outcome.code)
        hapticNotify('error')
      }
    } finally {
      setSaving(false)
    }
  }, [auth, onSaved, resources])

  const handleToggle = useCallback(() => {
    if (!dto || ownerSaving) return
    void save(!dto.enabled)
  }, [dto, ownerSaving, save])

  return (
    <ScreenFrame
      title="Уведомления" accountMasked={accountMasked} environment={environment}
      loading={dto === null && !snapshot.error}
      skeletons={[{ height: 96, label: 'Загрузка настроек уведомлений' }]}
      error={dto === null ? snapshot.error : null}
    >
      {dto && (
        <>
          <div className="lede tone-muted">События копирования в чат с ботом</div>
          {saveError && <ErrorBox title={describeError(saveError).title} hint="Настройка не изменилась — показано последнее подтверждённое состояние." />}
          {transportStale && !railOwnsOutage && (
            <div className="info-box notifications-safe-note" role="status">
              Показано последнее подтверждённое состояние. Данные требуют проверки перед изменением.
            </div>
          )}
          <section className="panel notifications-toggle-panel">
            <div className="notifications-toggle-body">
              <div className="notifications-toggle-title">Уведомления о сделках</div>
              <div className="notifications-toggle-hint tone-muted">
                {dto.enabled
                  ? 'Доставка включена: открытия, защиты и закрытия приходят в Telegram.'
                  : 'Доставка выключена. Копирование не меняется — сделки продолжают исполняться.'}
              </div>
            </div>
            <NotificationToggle enabled={dto.enabled} saving={saving || ownerSaving || transportStale} onToggle={handleToggle} />
          </section>
          <div className="panel">
            <Row label="Последняя доставка" value={dto.last_delivery_at ? formatTime(dto.last_delivery_at) : 'ещё не было'} />
            <Row label="В очереди" value={String(dto.pending)} />
            <Row label="Не доставлено ранее" value={String(dto.failed)} valueClass={failedCountTone(dto.failed) === 'danger' ? 'tone-danger' : ''} />
          </div>
          <div className="info-box notifications-safe-note">
            <ShieldIcon size={16} stroke="currentColor" check={false} />
            <span>Отключение уведомлений не влияет на торговлю</span>
          </div>
          <span data-notifications-saving={String(saving || ownerSaving)} hidden />
          <section className="panel">
            <h2 className="h2">Пример уведомления</h2>
            <p className="lede">
              Позиция сокращена. В сообщении будут инструмент, исполненный объём, цена и PnL закрытой части. История сохраняется и при выключенных уведомлениях.
            </p>
          </section>
        </>
      )}
    </ScreenFrame>
  )
}

export function NotificationToggle({ enabled, saving, onToggle }: {
  enabled: boolean; saving: boolean; onToggle: () => void
}) {
  return (
    <button
      type="button" role="switch" aria-checked={enabled} aria-label="Уведомления о сделках"
      aria-busy={saving} className={`switch${enabled ? ' on' : ''}`} disabled={saving}
      onClick={() => { hapticImpact('light'); onToggle() }}
    >
      <span className="switch-knob" aria-hidden />
    </button>
  )
}
