import type { MiniAppResources } from '../resources'
import type { NestedScreen } from '../navigation'
import { useHistory } from '../useHistory'
import { usePaging } from '../usePaging'
import { useLiveSnapshot, useResource } from '../useResource'
import { railSpeaks } from '../live'
import { ErrorBox } from '../components/ui'
import { describeError } from '../errors'
import { formatDateTime, formatDuration, formatPnl, formatPrice, formatQuantity } from '../format'
import { formatMoneyComponentValue, groupTradeFills, moneyIssue } from '../tradeView'
import { TradeEventRow } from '../components/TradeEventRow'
import { PositionCard } from './PositionsScreen'

const SOURCE_LABELS = { copy: 'Копирование', external: 'Внешние операции', mixed: 'Смешанные операции', unknown: 'Источник уточняется' } as const
const MONEY_LABELS = { commission: 'Торговые начисления', funding: 'Funding', builder: 'Комиссия Builder' } as const

export function PositionDetailScreen({ resources, symbol, side, active = true, foregroundSignal = 0 }: {
  resources: MiniAppResources; symbol: string; side: 'LONG' | 'SHORT'; active?: boolean; foregroundSignal?: number
}) {
  const { snapshot } = useResource({ resources, key: 'positions', active, foregroundSignal })
  const position = snapshot.data?.positions.find((p) => p.symbol === symbol && p.side === side)
  const railOwnsOutage = railSpeaks(useLiveSnapshot(resources), snapshot.data !== null)
  const snapshotStale = snapshot.data?.is_stale === true && !railOwnsOutage
  return (
    <div className="screen">
      <h1 className="h1">{symbol} · {side}</h1>
      {snapshot.error && !railOwnsOutage && <ErrorBox {...describeError(snapshot.error)} />}
      {position ? (
        <>
          <p className="lede num">{formatQuantity(position.qty, position.quantity_asset)}</p>
          <PositionCard position={position} />
          <p className="info-box">{snapshotStale ? 'Снимок устарел. Защита требует проверки. ' : ''}История этой позиции ещё уточняется. Отображается текущий снимок аккаунта.</p>
        </>
      ) : (
        <p className="info-box">{snapshot.data ? 'Позиция больше не отображается в текущем снимке. Проверьте закрытые сделки.' : 'Получаем данные позиции'}</p>
      )}
      <p className="freshness">Снимок: {formatDateTime(snapshot.data?.snapshot_captured_at)}</p>
    </div>
  )
}

export function TradeDetailScreen({ resources, tradeRef, onOpen, active = true, foregroundSignal = 0 }: {
  resources: MiniAppResources; tradeRef: string; onOpen: (route: NestedScreen) => void; active?: boolean; foregroundSignal?: number
}) {
  const detail = useHistory(resources.history, { kind: 'detail', tradeRef }, active, foregroundSignal)
  const data = detail.data && 'trade' in detail.data ? detail.data : null
  const resolution = detail.data && 'kind' in detail.data ? detail.data : null
  const events = useHistory(resources.history, { kind: 'events', tradeRef }, active && !!data, foregroundSignal)
  const [pagingEvents, startPagingEvents] = usePaging()
  const [pagingFills, startPagingFills] = usePaging()
  const isOpen = data?.trade.state === 'open'
  const positions = useResource({ resources, key: 'positions', enabled: isOpen, active: active && isOpen, foregroundSignal })
  const liveSnapshot = useLiveSnapshot(resources)
  const railOwnsOutage = railSpeaks(liveSnapshot, positions.snapshot.data !== null)
  const railOwnsDetailOutage = railSpeaks(liveSnapshot, true)
  const railOwnsEventsOutage = railSpeaks(liveSnapshot, events.data !== null)
  const trade = data?.trade

  if (resolution) {
    return (
      <div className="screen">
        <h1 className="h1">История сделки уточнена</h1>
        <p className="info-box">Исходная запись разделена на несколько эпизодов. Выберите эпизод для просмотра.</p>
        {resolution.targets.map((ref, i) => (
          <button type="button" className="btn btn-secondary" key={ref} onClick={() => onOpen({ kind: 'trade-detail', tradeRef: ref })}>Открыть эпизод {i + 1}</button>
        ))}
        <button type="button" className="btn btn-ghost" onClick={() => onOpen({ kind: 'trade-list', state: 'closed', period: 'all' })}>Открыть историю</button>
      </div>
    )
  }

  if (!trade || !data) {
    return (
      <div className="screen">
        <h1 className="h1">Детали сделки</h1>
        {detail.error ? (
          <>
            <ErrorBox {...describeError(detail.error)} />
            <button type="button" className="btn btn-ghost" onClick={() => onOpen({ kind: 'trade-list', state: 'open', period: 'all' })}>Мои позиции</button>
          </>
        ) : <div className="skeleton" style={{ minHeight: 300 }} />}
      </div>
    )
  }

  const live = positions.snapshot.data?.positions.find((p) => p.trade_ref === trade.trade_ref)
  const liveStale = positions.snapshot.data?.is_stale === true && !railOwnsOutage
  const net = trade.result_state === 'net_complete' && trade.net_pnl_usdt !== null
  const pnl = formatPnl(isOpen ? live?.unrealized_profit : net ? trade.net_pnl_usdt : trade.realized_pnl_gross_usdt)
  const summaryRows: Array<[string, string]> = [
    ['Всего на вход', formatQuantity(data.entry_qty, trade.quantity_asset)],
    ['Всего закрыто', formatQuantity(data.exit_qty, trade.quantity_asset)],
    ['Остаток', formatQuantity(data.remaining_qty, trade.quantity_asset)],
    ['Средний вход всех входов', formatPrice(data.average_entry)],
    ['Средний выход', formatPrice(data.average_exit)],
  ]

  return (
    <div className="screen">
      <h1 className="h1">{trade.symbol} · {trade.side ?? 'Направление уточняется'}</h1>
      <p className="lede">{isOpen ? 'Открыта' : 'Закрыта'} · {SOURCE_LABELS[trade.source]}</p>
      {detail.error && !railOwnsDetailOutage && <><ErrorBox {...describeError(detail.error)} /><p className="freshness">Показаны ранее полученные данные. Сверка продолжится автоматически.</p></>}
      {isOpen && (
        <>
          {positions.snapshot.error && !railOwnsOutage && <ErrorBox {...describeError(positions.snapshot.error)} />}
          {liveStale && <p className="position-warning" role="status">Снимок позиции не обновляется. PnL и статус защиты могут быть неточными.</p>}
          <p className="freshness">Снимок позиции: {formatDateTime(positions.snapshot.data?.snapshot_captured_at)}</p>
        </>
      )}
      <section className="panel account-summary">
        <h2 className="summary-label">{isOpen ? 'PnL сейчас' : net ? 'Итог сделки' : 'PnL до комиссий'}</h2>
        <div className={`summary-pnl num pnl-${pnl.tone}`}>{pnl.text}</div>
        {summaryRows.map(([label, value]) => <div key={label} className="summary-row"><span>{label}</span><strong className="num">{value}</strong></div>)}
      </section>
      <p className="freshness">
        Открыта: {formatDateTime(trade.opened_at)}<br />
        {trade.closed_at && <>Закрыта: {formatDateTime(trade.closed_at)}<br /></>}
        В позиции {formatDuration(trade.opened_at, trade.closed_at)}
      </p>
      {trade.quality !== 'complete' && <p className="info-box">Начало истории восстановлено не полностью. Неизвестные цены и объёмы не включены в расчёт.</p>}
      {isOpen && (live ? <PositionCard position={live} /> : <p className="info-box">Связь с актуальным снимком позиции уточняется. Статус защиты не подтверждён этим экраном.</p>)}
      <h2 className="h2">Финансовый результат</h2>
      <section className="panel account-summary">
        <div className="summary-row">
          <span>{net ? (isOpen ? 'PnL с начислениями' : 'Итог сделки') : isOpen ? 'PnL закрытой части до комиссий' : 'PnL до комиссий'}</span>
          <strong className="num">{formatPnl(net ? trade.net_pnl_usdt : trade.realized_pnl_gross_usdt).text}</strong>
        </div>
        {data.money && (['commission', 'funding', 'builder'] as const).map((key) => (
          <div className="summary-row" key={key}><span>{MONEY_LABELS[key]}</span><strong className="num">{formatMoneyComponentValue(key, data.money![key])}</strong></div>
        ))}
        {!net && <div className="summary-row"><span>Итог с начислениями</span><strong className="num">Уточняется</strong></div>}
      </section>
      {data.money?.issues.length
        ? <ul className="money-issues">{data.money.issues.map((issue) => <li key={issue}>{moneyIssue(issue)}</li>)}</ul>
        : !net && <p className="info-box">Состав начислений ещё не подтверждён.</p>}
      <p className="freshness">Сверка начислений: {formatDateTime(data.money?.as_of)}</p>
      <h2 className="h2">События сделки</h2>
      {!events.data && !events.error && <p role="status" className="info-box">Получаем события и исполнения сделки…</p>}
      {events.data?.events.length === 0 && <p className="info-box">События пока не восстановлены. Это не означает отсутствие исполнений.</p>}
      {events.error && !railOwnsEventsOutage && <ErrorBox {...describeError(events.error)} />}
      {events.data?.events.map((event) => <TradeEventRow key={event.event_ref} event={event} />)}
      {events.data?.next_events_cursor && (
        <button type="button" className="btn btn-secondary" disabled={pagingEvents || events.changed} onClick={() => startPagingEvents(() => events.events())}>
          {pagingEvents ? 'Загружаем…' : 'Ещё события'}
        </button>
      )}
      <h2 className="h2">Исполнения</h2>
      {events.data?.fills.length === 0 && <p className="info-box">Исполнения пока недоступны. Объёмы и результат могут уточняться.</p>}
      {groupTradeFills(events.data?.fills ?? []).map((group) => (
        <details className="panel fill-details" key={group.key}>
          <summary>{formatDateTime(group.items[0].executed_at)} · {group.items[0].role === 'entry' ? 'Вход' : 'Выход'} · исполнений загружено: {group.items.length}</summary>
          {group.items.map((fill) => (
            <div key={`${fill.trade_id}:${fill.role}`}>
              <p>{formatDateTime(fill.executed_at)} · {formatQuantity(fill.allocated_quantity, trade.quantity_asset)} по {formatPrice(fill.price)}</p>
              <p>PnL доли до комиссий: {formatPnl(fill.allocated_realized_pnl).text}</p>
            </div>
          ))}
        </details>
      ))}
      {events.data?.next_fills_cursor && (
        <button type="button" className="btn btn-secondary" disabled={pagingFills || events.changed} onClick={() => startPagingFills(() => events.fills())}>
          {pagingFills ? 'Загружаем…' : 'Ещё исполнения'}
        </button>
      )}
    </div>
  )
}
