export const ACTIVITY_TIME_LABELS = { today: 'Сегодня', yesterday: 'Вчера', earlier: 'Ранее' } as const
export type ActivityDayBucket = keyof typeof ACTIVITY_TIME_LABELS

const dayKeyOf = (d: Date) => `${d.getFullYear()}-${d.getMonth()}-${d.getDate()}`

export function dayBucket(iso: string | null | undefined, now: Date): ActivityDayBucket {
  if (!iso) return 'earlier'
  const date = new Date(iso)
  if (Number.isNaN(date.getTime())) return 'earlier'
  const key = dayKeyOf(date)
  if (key === dayKeyOf(now)) return 'today'
  const yesterday = new Date(now)
  yesterday.setDate(now.getDate() - 1)
  return key === dayKeyOf(yesterday) ? 'yesterday' : 'earlier'
}
