/** Pure Settings view-model (эталон 06-settings, P2.3).
 *
 * Maps authoritative backend states into the row values shown on the
 * Settings root.  Nothing here invents facts: stale/degraded states are
 * never presented as "Всё работает". */

import type { LabeledTone, StatusTone } from './statusTones'
import type { SystemState } from './types'

export type SettingsTone = StatusTone
export type SettingValue = LabeledTone

const NON_READY_SYSTEM_STATUS: Partial<Record<SystemState, SettingValue>> = {
  stale: { label: 'Данные устарели', tone: 'warning' },
  degraded: { label: 'Требует проверки', tone: 'warning' },
  blocked: { label: 'Требует действия', tone: 'danger' },
}

/** «Статус Aster» row value: «Всё работает» requires a ready system AND a
 * captured snapshot.  Ready without a snapshot has not proven end-to-end
 * freshness yet and reads «Ожидание данных» instead. */
export function systemStatusValue(
  state: SystemState,
  snapshotCapturedAt?: string | null,
): SettingValue {
  if (state === 'ready') {
    return snapshotCapturedAt
      ? { label: 'Всё работает', tone: 'success' }
      : { label: 'Ожидание данных', tone: 'muted' }
  }
  return NON_READY_SYSTEM_STATUS[state] ?? { label: 'Неизвестно', tone: 'muted' }
}

/** «Уведомления» row value from the authoritative dashboard flag. */
export function notificationsValue(enabled: boolean): SettingValue {
  return enabled
    ? { label: 'Включены', tone: 'success' }
    : { label: 'Отключены', tone: 'muted' }
}
