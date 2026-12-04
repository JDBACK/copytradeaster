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

export function failedCountTone(failed: number): 'muted' | 'danger' {
  return failed > 0 ? 'danger' : 'muted'
}

export function formatAge(
  ageSeconds: number | null | undefined,
  options?: { showJustNow?: boolean; capMinutes?: boolean },
): string {
  if (typeof ageSeconds !== 'number' || !Number.isFinite(ageSeconds) || ageSeconds < 0) return '—'
  if ((options?.showJustNow ?? true) && ageSeconds < 5) return 'только что'
  if (ageSeconds < 60) return `${Math.floor(ageSeconds)} сек назад`
  const minutes = Math.floor(ageSeconds / 60)
  if (!(options?.capMinutes ?? true) || minutes < 60) return `${minutes} мин назад`
  return `${Math.floor(minutes / 60)} ч назад`
}
