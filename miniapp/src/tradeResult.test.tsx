import { readFileSync } from 'node:fs'
import { describe, expect, it } from 'vitest'
import { renderToStaticMarkup } from 'react-dom/server'
import { makeMoney, makeTrade, noop } from '../test/fixtures'
import { TradeSummaryCard } from './components/TradeSummaryCard'
import { formatMoneyComponentValue } from './tradeView'

const netMoney = {
  gross: '10', net: '9.42',
  commission: makeMoney('-0.58'), funding: makeMoney('0'), builder: makeMoney('0'),
  result_state: 'net_complete', issues: [], as_of: '2026-09-13T02:01:00Z', revision: 3,
}

describe('trade result presentation', () => {
  it('shows the proven net as the single trade result', () => {
    const html = renderToStaticMarkup(
      <TradeSummaryCard trade={makeTrade({ net_pnl_usdt: '9.42', result_state: 'net_complete', money: netMoney })} onOpen={noop} />,
    )
    expect(html).toContain('Итог сделки')
    expect(html).toContain('+9,42 USDT')
    expect(html).not.toContain('до комиссий')
  })

  it('keeps the honest gross label while the net is not proven', () => {
    const html = renderToStaticMarkup(
      <TradeSummaryCard trade={makeTrade({ money: { ...netMoney, net: null, result_state: 'gross_only' } })} onOpen={noop} />,
    )
    expect(html).toContain('PnL до комиссий')
    expect(html).toContain('+10,00 USDT')
    expect(html).not.toContain('Итог сделки')
  })

  it('never prints a second result row once the net is proven', () => {
    const source = readFileSync(new URL('./screens/TradeDetailScreen.tsx', import.meta.url), 'utf8')
    expect(source).toContain('{!net && <div className="summary-row"><span>Итог с начислениями</span>')
    expect(source).toContain('formatPnl(net ? trade.net_pnl_usdt : trade.realized_pnl_gross_usdt)')
  })

  it('explains a zero complete Builder fee as included in trading commission', () => {
    expect(formatMoneyComponentValue('builder', makeMoney('0', 'complete'))).toBe('Включена в комиссию')
    expect(formatMoneyComponentValue('builder', makeMoney('0.12', 'complete'))).toContain('0,12')
    expect(formatMoneyComponentValue('builder', makeMoney('0', 'unavailable'))).toBe('Не проверено')
    expect(formatMoneyComponentValue('commission', makeMoney('-0.58', 'complete'))).toContain('0,58')
  })
})
