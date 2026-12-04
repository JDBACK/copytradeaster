import { useEffect, useMemo, useState } from 'react'
import type { AuthContext } from '../api'
import type { MiniAppResources } from '../resources'
import { useLiveSnapshot, useScreenResources } from '../useResource'
import { railSpeaks } from '../live'
import { useResourceScope } from '../resourceScopeContext'
import { useHistory } from '../useHistory'
import { usePaging } from '../usePaging'
import type { ActivityFilter } from '../types'
import type { NestedScreen } from '../navigation'
import { ACTIVITY_TIME_LABELS, dayBucket } from '../activityView'
import { AccountBrand, ErrorBox } from '../components/ui'
import { TradeEventRow } from '../components/TradeEventRow'
import { describeError } from '../errors'
import { hapticImpact } from '../telegram'

const FILTERS: ReadonlyArray<[ActivityFilter, string]> = [['all', 'Все'], ['trade', 'Сделки'], ['system', 'Система']]
const EMPTY_COPY: Record<ActivityFilter, string> = { all: 'Событий пока нет', trade: 'Сделок пока нет', system: 'Системных событий пока нет' }

export function ActivityScreen({
  auth, resources: providedResources, accountMasked, environment,
  active = true, warm = true, invalidateSignal = 0, foregroundSignal = 0, onOpen = () => {},
}: {
  auth: AuthContext; resources?: MiniAppResources; accountMasked?: string | null; environment?: string | null
  active?: boolean; warm?: boolean; invalidateSignal?: number; foregroundSignal?: number; onOpen?: (route: NestedScreen) => void
}) {
  const scope = useResourceScope()
  const resources = useScreenResources(providedResources ?? scope ?? undefined, auth)
  const [filter, setFilter] = useState<ActivityFilter>('all')
  const [paging, startPaging] = usePaging()
  const [calendar, setCalendar] = useState(() => new Date())
  const calendarDay = calendar.toDateString()
  const feed = useHistory(
    resources.history,
    { kind: 'feed', filter },
    active || (warm && !resources.history.get({ kind: 'feed', filter }).data),
    foregroundSignal + invalidateSignal,
  )
  const railOwnsOutage = railSpeaks(useLiveSnapshot(resources), feed.data !== null)

  useEffect(() => {
    if (!active) return
    const update = () => setCalendar(new Date())
    update()
    const now = new Date()
    const timer = setTimeout(update, new Date(now.getFullYear(), now.getMonth(), now.getDate() + 1).getTime() - now.getTime() + 50)
    return () => clearTimeout(timer)
  }, [active, foregroundSignal, calendarDay])

  const groups = useMemo(
    () => (['today', 'yesterday', 'earlier'] as const).map((bucket) => ({
      bucket,
      items: feed.data?.items.filter((item) => dayBucket(item.occurred_at, calendar) === bucket) ?? [],
    })),
    [feed.data?.items, calendar],
  )

  return (
    <div className="screen">
      <AccountBrand accountMasked={accountMasked} environment={environment} />
      <h1 className="h1">Активность</h1>
      <div className="segmented" role="tablist" aria-label="Фильтр журнала">
        {FILTERS.map(([v, label]) => (
          <button type="button" role="tab" key={v} className={`segmented-item${filter === v ? ' active' : ''}`} aria-selected={filter === v} onClick={() => { setFilter(v); hapticImpact('light') }}>
            {label}
          </button>
        ))}
      </div>
      {!!feed.data?.pending.length && (
        <section className="panel">
          <h2 className="h2">В процессе</h2>
          {feed.data.pending.map((op, i) => <p key={`${op.symbol}:${op.operation}:${i}`}>{op.state === 'UNKNOWN' ? 'Проверяем результат на бирже' : 'Ожидаем подтверждения'} {op.symbol ?? ''}</p>)}
        </section>
      )}
      {feed.error && !railOwnsOutage && <ErrorBox {...describeError(feed.error)} />}
      {!feed.data && !feed.error && <div className="skeleton" style={{ minHeight: 240 }} aria-label="Загрузка журнала" />}
      {feed.data?.items.length === 0 && <p className="info-box">{EMPTY_COPY[filter]}</p>}
      {groups.filter((g) => g.items.length).map((group) => (
        <section key={group.bucket} aria-label={ACTIVITY_TIME_LABELS[group.bucket]}>
          <h2 className="activity-day-label">{ACTIVITY_TIME_LABELS[group.bucket]}</h2>
          {group.items.map((event) => <TradeEventRow key={event.event_ref} event={event} onOpen={(tradeRef) => onOpen({ kind: 'trade-detail', tradeRef })} />)}
        </section>
      ))}
      {feed.data?.next_cursor && (
        <button type="button" className="btn btn-secondary" disabled={paging} onClick={() => startPaging(() => feed.more())}>
          {paging ? 'Загружаем…' : 'Показать ещё'}
        </button>
      )}
    </div>
  )
}
