import { useState } from 'react'
import type { MiniAppResources } from '../resources'
import { positionRoute, type NestedScreen } from '../navigation'
import type { TradePeriod } from '../types'
import { useLiveSnapshot, useResource } from '../useResource'
import { railSpeaks } from '../live'
import { useHistory } from '../useHistory'
import { usePaging } from '../usePaging'
import { orderedPositions } from '../tradeView'
import { PositionSummaryCard } from '../components/PositionSummaryCard'
import { TradeSummaryCard } from '../components/TradeSummaryCard'
import { ErrorBox } from '../components/ui'
import { describeError } from '../errors'
import { formatDateTime } from '../format'

const PERIODS: ReadonlyArray<[TradePeriod, string]> = [['7d', '7 дней'], ['30d', '30 дней'], ['all', 'Вся доступная']]

export function ClosedTrades({ resources, onOpen, active = true, preview = false, initialPeriod = 'all', foregroundSignal = 0 }: {
  resources: MiniAppResources; onOpen: (route: NestedScreen) => void
  active?: boolean; preview?: boolean; initialPeriod?: TradePeriod; foregroundSignal?: number
}) {
  const [period, setPeriod] = useState<TradePeriod>(initialPeriod)
  const [paging, startPaging] = usePaging()
  const [search, setSearch] = useState('')
  const [symbol, setSymbol] = useState('')
  const history = useHistory(resources.history, { kind: 'trades', period, symbol, limit: preview ? 3 : 20 }, active, foregroundSignal)
  const railOwnsOutage = railSpeaks(useLiveSnapshot(resources), history.data !== null)

  return (
    <>
      {!preview && (
        <>
          <div className="history-segments" aria-label="Период истории">
            {PERIODS.map(([v, label]) => <button key={v} type="button" aria-pressed={period === v} onClick={() => setPeriod(v)}>{label}</button>)}
          </div>
          <form className="history-search" onSubmit={(e) => { e.preventDefault(); setSymbol(search.trim().toUpperCase()) }}>
            <label>Инструмент<input value={search} onChange={(e) => setSearch(e.target.value)} placeholder="BTCUSDT" maxLength={24} /></label>
            <button type="submit" className="btn btn-secondary">Найти</button>
          </form>
        </>
      )}
      {history.data && (
        <>
          <p className="freshness">{history.data.coverage_from ? `История доступна с ${formatDateTime(history.data.coverage_from)}` : 'Диапазон истории уточняется'} · {history.data.coverage_complete ? 'сверена' : 'может быть неполной'}</p>
          <p className="freshness">Последняя сверка: {formatDateTime(history.data.as_of)}</p>
        </>
      )}
      {history.error && !railOwnsOutage && <ErrorBox {...describeError(history.error)} />}
      {!history.data && !history.error && <div className="skeleton" style={{ minHeight: 240 }} aria-label="Загрузка истории" />}
      {history.data?.items.map((trade) => <TradeSummaryCard key={trade.trade_ref} trade={trade} onOpen={() => onOpen({ kind: 'trade-detail', tradeRef: trade.trade_ref })} />)}
      {history.data?.items.length === 0 && <p className="info-box">{history.data.coverage_from ? 'Закрытых сделок за этот период нет' : 'Загружаем историю. Доступный диапазон пока не подтверждён.'}</p>}
      {history.data?.next_cursor && (
        <button type="button" className="btn btn-secondary" disabled={paging || history.changed} onClick={() => preview ? onOpen({ kind: 'trade-list', state: 'closed', period }) : startPaging(() => history.more())}>
          {paging ? 'Загружаем…' : preview ? 'Вся история' : 'Показать ещё 20'}
        </button>
      )}
    </>
  )
}

export function TradeListScreen({ resources, route, onOpen, active = true, foregroundSignal = 0 }: {
  resources: MiniAppResources; route: Extract<NestedScreen, { kind: 'trade-list' }>
  onOpen: (route: NestedScreen) => void; active?: boolean; foregroundSignal?: number
}) {
  const [search, setSearch] = useState('')
  const [attention, setAttention] = useState(route.attention ?? false)
  const positions = useResource({ resources, key: 'positions', active: active && route.state === 'open', enabled: route.state === 'open', foregroundSignal })
  const data = positions.snapshot.data
  const railOwnsOutage = railSpeaks(useLiveSnapshot(resources), data !== null)
  const filtered = data ? orderedPositions(data.positions, attention, search) : []

  return (
    <div className="screen">
      <h1 className="h1">{route.state === 'closed' ? 'Закрытые сделки' : 'Открытые позиции'}</h1>
      {route.state === 'closed' ? (
        <ClosedTrades resources={resources} onOpen={onOpen} active={active} initialPeriod={route.period} foregroundSignal={foregroundSignal} />
      ) : (
        <>
          <label className="history-search">Инструмент<input value={search} onChange={(e) => setSearch(e.target.value)} placeholder="Поиск по инструменту" maxLength={24} /></label>
          <div className="history-segments">
            <button type="button" aria-pressed={!attention} onClick={() => setAttention(false)}>Все</button>
            <button type="button" aria-pressed={attention} onClick={() => setAttention(true)}>Требуют внимания</button>
          </div>
          {positions.snapshot.error && !railOwnsOutage && <ErrorBox {...describeError(positions.snapshot.error)} />}
          {!data && !positions.snapshot.error && <div className="skeleton" style={{ minHeight: 240 }} />}
          {data?.is_stale === true && !railOwnsOutage && <p className="position-warning" role="status">Снимок позиций не обновляется. Статус защиты может быть неполным.</p>}
          {data && filtered.map((p) => <PositionSummaryCard key={`${p.symbol}:${p.side}`} position={p} onOpen={() => onOpen(positionRoute(p))} />)}
          {data && !filtered.length && <p className="info-box">{data.snapshot_captured_at ? 'По выбранному фильтру позиций нет' : 'Получаем данные позиций'}</p>}
        </>
      )}
    </div>
  )
}
