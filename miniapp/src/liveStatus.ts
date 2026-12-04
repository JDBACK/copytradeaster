import type { LiveHealth, LiveSnapshot } from './live'
import { formatAge } from './statusTones'

const LIVE_LABELS: Record<Exclude<LiveHealth, 'stale'>, string> = {
  live: 'LIVE',
  connecting: 'Подключаем live…',
  reconnecting: 'Восстанавливаем связь…',
}

function ageLabel(lastUpdatedAt: number, now: number): string {
  if (!lastUpdatedAt) return 'последняя сверка неизвестна'
  return formatAge(Math.max(0, Math.floor((now - lastUpdatedAt) / 1000)), { showJustNow: false, capMinutes: false })
}

export function liveStatusLabel(snapshot: LiveSnapshot, now: number): string {
  return snapshot.health === 'stale'
    ? `Нет связи · ${ageLabel(snapshot.lastUpdatedAt, now)}`
    : LIVE_LABELS[snapshot.health]
}

export const liveStatusVerdict = (snapshot: LiveSnapshot): string =>
  snapshot.health === 'stale' ? 'Нет связи' : LIVE_LABELS[snapshot.health]

export const liveStatusAge = (snapshot: LiveSnapshot, now: number): string =>
  ageLabel(snapshot.lastUpdatedAt, now)
