/** Notifications screen (nested, эталон 06-settings, P2.3).
 *
 * One toggle (role="switch") backed by the shared application use case.
 * The UI flips only on the server-confirmed DTO; a failed save keeps the
 * last confirmed state; double taps cannot start a second mutation. */

import { useCallback, useState } from 'react'
import { api, type AuthContext } from '../api'
import { failedCountTone } from '../notificationsView'
import { hapticImpact, hapticNotify } from '../telegram'
import { AccountBrand, ErrorBox, Row } from '../components/ui'
import { describeError } from '../errors'
import { formatTime } from '../format'
import { railSpeaks } from '../live'
import { MiniAppResources } from '../resources'
import { useLiveSnapshot, useResource, useScreenResources } from '../useResource'
import {
  runAmbiguousMutation,
  strengthForMutation,
  useUnknownMutationResolver,
} from '../useMutation'

export function NotificationsScreen({
  auth,
  accountMasked,
  environment,
  active = true,
  onSaved,
  resources: providedResources,
  foregroundSignal,
}: {
  auth: AuthContext
  accountMasked?: string | null
  environment?: string | null
  active?: boolean
  /** Fired after a successful save so the shell can stale dependent tabs. */
  onSaved?: () => void
  resources?: MiniAppResources
  foregroundSignal?: number
}) {
  const [saving, setSaving] = useState(false)
  const [saveError, setSaveError] = useState<string | null>(null)
  const resources = useScreenResources(providedResources, auth)
  const liveSnapshot = useLiveSnapshot(resources)
  const ownerMutationState = resources.mutationState('notifications')
  const resource = useResource({
    resources,
    key: 'notifications',
    active,
    strength: strengthForMutation('weak', ownerMutationState === 'unknown'),
    foregroundSignal,
  })
  const dto = resource.snapshot.data
  const ownerSaving = ownerMutationState !== null
  const transportUnhealthy =
    resource.snapshot.error !== null || liveSnapshot.health === 'stale'
  const transportStale = dto !== null && transportUnhealthy
  const railOwnsOutage = railSpeaks(liveSnapshot, dto !== null)

  const handleUnknownResolved = useCallback(() => {
    resources.invalidate(['dashboard'])
  }, [resources])

  useUnknownMutationResolver({
    resources,
    mutationKey: 'notifications',
    snapshot: resource.snapshot,
    onResolved: handleUnknownResolved,
  })

  const save = useCallback(
    async (next: boolean) => {
      setSaving(true)
      setSaveError(null)
      try {
        const outcome = await runAmbiguousMutation({
          resources,
          mutationKey: 'notifications',
          resourceKey: 'notifications',
          unknownReason: 'notifications',
          mutate: () => api.setNotifications(auth, next),
          isVerified: (current) => current.enabled === next,
          publishVerified: true,
          invalidateOnSuccess: ['dashboard'],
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
    },
    [auth, onSaved, resources],
  )

  const handleToggle = useCallback(() => {
    if (!dto || ownerSaving) return
    void save(!dto.enabled)
  }, [dto, ownerSaving, save])

  const brand = <AccountBrand accountMasked={accountMasked} environment={environment} />

  if (dto === null) {
    if (resource.snapshot.error) {
      const copy = describeError(resource.snapshot.error)
      return (
        <div className="screen">
          {brand}
          <h1 className="h1" style={{ marginTop: 4 }}>
            Уведомления
          </h1>
          <ErrorBox title={copy.title} hint={copy.hint} />
        </div>
      )
    }
    return (
      <div className="screen">
        {brand}
        <h1 className="h1" style={{ marginTop: 4 }}>
          Уведомления
        </h1>
        <div
          className="skeleton"
          style={{ minHeight: 96 }}
          aria-label="Загрузка настроек уведомлений"
        />
      </div>
    )
  }

  return (
    <div className="screen">
      {brand}
      <h1 className="h1" style={{ marginTop: 4 }}>
        Уведомления
      </h1>
      <div className="lede tone-muted">События копирования в чат с ботом</div>

      {saveError && (
        <ErrorBox
          title={describeError(saveError).title}
          hint="Настройка не изменилась — показано последнее подтверждённое состояние."
        />
      )}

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
        <NotificationToggle
          enabled={dto.enabled}
          saving={saving || ownerSaving || transportStale}
          onToggle={handleToggle}
        />
      </section>

      <div className="panel">
        <Row
          label="Последняя доставка"
          value={dto.last_delivery_at ? formatTime(dto.last_delivery_at) : 'ещё не было'}
        />
        <Row label="В очереди" value={String(dto.pending)} />
        <Row
          label="Не доставлено ранее"
          value={String(dto.failed)}
          valueClass={failedCountTone(dto.failed) === 'danger' ? 'tone-danger' : ''}
        />
      </div>

      <div className="info-box notifications-safe-note">
        <svg width="16" height="16" viewBox="0 0 24 24" fill="none" aria-hidden>
          <path
            d="M12 3.5 19 6v5.2c0 4.6-2.9 7.6-7 9.3-4.1-1.7-7-4.7-7-9.3V6l7-2.5Z"
            stroke="currentColor"
            strokeWidth="1.6"
            strokeLinejoin="round"
          />
        </svg>
        <span>Отключение уведомлений не влияет на торговлю</span>
      </div>

      <span data-notifications-saving={String(saving || ownerSaving)} hidden />
      <section className="panel"><h2 className="h2">Пример уведомления</h2><p className="lede">Позиция сокращена. В сообщении будут инструмент, исполненный объём, цена и PnL закрытой части. История сохраняется и при выключенных уведомлениях.</p></section>
    </div>
  )
}

/** Accessible switch: button with role="switch"; disabled while saving so a
 * double tap cannot start a second mutation. */
export function NotificationToggle({
  enabled,
  saving,
  onToggle,
}: {
  enabled: boolean
  saving: boolean
  onToggle: () => void
}) {
  return (
    <button
      type="button"
      role="switch"
      aria-checked={enabled}
      aria-label="Уведомления о сделках"
      aria-busy={saving}
      className={`switch${enabled ? ' on' : ''}`}
      disabled={saving}
      onClick={() => {
        hapticImpact('light')
        onToggle()
      }}
    >
      <span className="switch-knob" aria-hidden />
    </button>
  )
}
