import type { LabeledTone, StatusTone } from './statusTones'
import type { SystemState } from './types'

export type SettingsTone = StatusTone
export type SettingValue = LabeledTone

const NON_READY_SYSTEM_STATUS: Partial<Record<SystemState, SettingValue>> = {
  stale: { label: 'Данные устарели', tone: 'warning' },
  degraded: { label: 'Требует проверки', tone: 'warning' },
  blocked: { label: 'Требует действия', tone: 'danger' },
}

export function systemStatusValue(state: SystemState, snapshotCapturedAt?: string | null): SettingValue {
  if (state === 'ready') {
    return snapshotCapturedAt
      ? { label: 'Всё работает', tone: 'success' }
      : { label: 'Ожидание данных', tone: 'muted' }
  }
  return NON_READY_SYSTEM_STATUS[state] ?? { label: 'Неизвестно', tone: 'muted' }
}

export const notificationsValue = (enabled: boolean): SettingValue =>
  enabled ? { label: 'Включены', tone: 'success' } : { label: 'Отключены', tone: 'muted' }
