import { useId, useState } from 'react'
import type { AuthContext } from '../api'
import { AccountBrand, ErrorBox } from '../components/ui'
import { WarningIcon } from '../components/icons'
import { describeError } from '../errors'
import { formatPnl, formatPrice, formatUsdt } from '../format'
import { PROTECTION_WARNING } from '../protectionWarning'
import type { PositionSummaryDTO } from '../types'
import { positionRoute, type NestedScreen } from '../navigation'
import { MiniAppResources } from '../resources'
import { useLiveSnapshot, useResource, useScreenResources } from '../useResource'
import { railSpeaks } from '../live'
import { PositionSummaryCard } from '../components/PositionSummaryCard'
import { orderedPositions } from '../tradeView'
import { ClosedTrades } from './TradeListScreen'

export function PositionsScreen({
  auth, accountMasked, environment, active = true, warm = true,
  resources: providedResources, foregroundSignal, onOpen = () => {},
}: {
  auth: AuthContext; accountMasked?: string | null; environment?: string | null
  active?: boolean; warm?: boolean; resources?: MiniAppResources; foregroundSignal?: number; onOpen?: (screen: NestedScreen) => void
}) {
  const resources = useScreenResources(providedResources, auth)
  const [segment, setSegment] = useState<'open' | 'closed'>('open')
  const [attention, setAttention] = useState(false)
  const panelPrefix = useId()
  const openPanelId = `${panelPrefix}-open`
  const closedPanelId = `${panelPrefix}-closed`
  const resource = useResource({ resources, key: 'positions', enabled: warm || active, active: active && segment === 'open', foregroundSignal })
  const data = resource.snapshot.data
  const railOwnsOutage = railSpeaks(useLiveSnapshot(resources), data !== null)
  const snapshotStale = data?.is_stale === true && !railOwnsOutage
  const positions = orderedPositions(data?.positions ?? [], attention)

  return (
    <div className="screen">
      <AccountBrand accountMasked={accountMasked} environment={environment} />
      <h1 className="h1">Позиции</h1>
      <div className="history-segments" role="tablist" aria-label="Состояние позиций">
        <button type="button" role="tab" aria-selected={segment === 'open'} aria-controls={openPanelId} onClick={() => setSegment('open')}>
          Открытые {data?.count ?? '—'}
        </button>
        <button type="button" role="tab" aria-selected={segment === 'closed'} aria-controls={closedPanelId} onClick={() => setSegment('closed')}>
          Закрытые
        </button>
      </div>
      <div id={closedPanelId} role="tabpanel" hidden={segment !== 'closed'}>
        <ClosedTrades resources={resources} onOpen={onOpen} active={active && segment === 'closed'} preview foregroundSignal={foregroundSignal} />
      </div>
      <div id={openPanelId} role="tabpanel" hidden={segment !== 'open'} className="history-stack">
        {resource.snapshot.error && !railOwnsOutage && <ErrorBox {...describeError(resource.snapshot.error)} />}
        {!data && !resource.snapshot.error && <div className="skeleton" style={{ minHeight: 240 }} aria-label="Загрузка позиций" />}
        {snapshotStale && <p className="position-warning" role="status">Снимок позиций не обновляется. Статус защиты может быть неполным.</p>}
        {data?.positions.some((p) => p.protection_state !== 'protected') && (
          <div className="history-segments">
            <button type="button" aria-pressed={!attention} onClick={() => setAttention(false)}>Все</button>
            <button type="button" aria-pressed={attention} onClick={() => setAttention(true)}>Требуют внимания</button>
          </div>
        )}
        {positions.slice(0, 3).map((p) => (
          <PositionSummaryCard key={`${p.symbol}:${p.side}`} position={p} onOpen={() => onOpen(positionRoute(p))} />
        ))}
        {data && positions.length === 0 && (
          <p className="info-box">
            {!data.snapshot_captured_at ? 'Получаем данные аккаунта' : attention ? 'Нет позиций с проблемой защиты' : 'Нет открытых позиций'}
          </p>
        )}
        {positions.length > 3 && (
          <button type="button" className="btn btn-secondary" onClick={() => onOpen({ kind: 'trade-list', state: 'open', period: 'all', attention })}>
            Показать все {positions.length}
          </button>
        )}
      </div>
    </div>
  )
}

export function PositionCard({ position }: { position: PositionSummaryDTO }) {
  const pnl = formatPnl(position.unrealized_profit)
  const upper = position.symbol.toUpperCase()
  const coinClass = upper.startsWith('BTC') ? 'btc' : upper.startsWith('ETH') ? 'eth' : ''
  const coinInitial = coinClass === 'btc' ? '₿' : coinClass === 'eth' ? 'Ξ' : position.symbol.slice(0, 1)
  const warning = PROTECTION_WARNING[position.protection_state]
  const rows: Array<[string, string]> = [
    ['Вход', formatPrice(position.entry_price)],
    ['Сейчас', formatPrice(position.mark_price)],
    ['Stop', position.stop_price ? formatPrice(position.stop_price) : '—'],
    ...(position.take_profit_price ? [['Take Profit', formatPrice(position.take_profit_price)] as [string, string]] : []),
    ['Риск до Stop', position.risk_to_stop_usdt != null ? formatUsdt(position.risk_to_stop_usdt) : '—'],
    ['Плечо', `${position.leverage}× авто`],
  ]

  return (
    <section className="position-card" aria-label={`Позиция ${position.symbol} ${position.side}`}>
      <div className="position-card-header">
        <div className="position-symbol-group">
          <div className={`coin-icon ${coinClass}`} aria-hidden>{coinInitial}</div>
          <div><div className="position-symbol">{position.symbol}</div></div>
          <span className={`side-badge ${position.side === 'LONG' ? 'long' : 'short'}`}>{position.side}</span>
        </div>
        <div className={`position-pnl num pnl-${pnl.tone}`}>{pnl.text}</div>
      </div>
      {warning && <div className="position-warning" role="alert"><WarningIcon size={16} /><span>{warning}</span></div>}
      <div className="position-table">
        {rows.map(([label, value]) => (
          <div key={label} className="position-row">
            <span className="position-row-label">{label}</span>
            <span className="position-row-value num">{value}</span>
          </div>
        ))}
      </div>
    </section>
  )
}
