/** Shared status tones, labelled-tone pairs, trust rail items and age copy.
 *
 * Single source of truth for the semantic tone palette across System Status,
 * Settings, Account + Builder and Live Status view-models. */

export type StatusTone = 'success' | 'warning' | 'danger' | 'muted'

export interface LabeledTone {
  label: string
  tone: StatusTone
}

export interface TrustItem {
  key: string
  label: string
  done: boolean
}

/** Honest Russian relative age copy from seconds; never a health verdict. */
export function formatAge(
  ageSeconds: number | null | undefined,
  options?: { showJustNow?: boolean; capMinutes?: boolean },
): string {
  if (typeof ageSeconds !== 'number' || !Number.isFinite(ageSeconds) || ageSeconds < 0) {
    return '—'
  }
  const showJustNow = options?.showJustNow ?? true
  const capMinutes = options?.capMinutes ?? true
  if (showJustNow && ageSeconds < 5) return 'только что'
  if (ageSeconds < 60) return `${Math.floor(ageSeconds)} сек назад`
  const minutes = Math.floor(ageSeconds / 60)
  if (!capMinutes || minutes < 60) return `${minutes} мин назад`
  const hours = Math.floor(minutes / 60)
  return `${hours} ч назад`
}
