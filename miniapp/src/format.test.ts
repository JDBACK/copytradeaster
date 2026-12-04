import { describe, expect, it } from 'vitest'
import { formatFeeRate, formatPercent, formatPnl, formatPrice, formatTime, formatUsdt } from './format'

describe('russian formatting', () => {
  it('renders fee rates, risk percents, USDT, and time-of-day', () => {
    expect([formatFeeRate('0.0001'), formatFeeRate('0.001'), formatFeeRate(0.0005)])
      .toEqual(['до 0,01%', 'до 0,1%', 'до 0,05%'])
    expect([
      formatPercent('0.01'), formatPercent('0.015'), formatPercent('0.0001'),
      formatPercent(0), formatPercent('1'), formatPercent(null), formatPercent('garbage'),
    ]).toEqual(['1%', '1,5%', '0,01%', '0%', '100%', '—', '—'])
    expect(formatUsdt(1000)).toMatch(/1\s000 USDT/)
    expect([formatUsdt('12.34'), formatUsdt(null)]).toEqual(['12,34 USDT', '—'])
    expect(formatTime(null)).toBe('—')
    expect(formatTime('2026-08-31T12:41:00+00:00')).toMatch(/^\d{2}:\d{2}$/)
  })

  it('formats prices, PnL, and preserves small amounts without false zero', () => {
    expect(formatPrice('60120.5')).toMatch(/60\s120,5/)
    expect([formatPrice(null), formatPrice('0.000000123')]).toEqual(['—', '0,000000123'])
    expect(formatPnl('124.8')).toEqual({ text: '+124,80 USDT', tone: 'positive' })
    expect(formatPnl('-18.2')).toEqual({ text: '−18,20 USDT', tone: 'negative' })
    expect(formatPnl('0')).toEqual({ text: '0,00 USDT', tone: 'neutral' })
    expect(formatPnl('-0')).toEqual({ text: '0,00 USDT', tone: 'neutral' })
    expect(formatPnl(null)).toEqual({ text: '—', tone: 'neutral' })
    expect(formatPnl('0.001')).toEqual({ text: '+< 0,01 USDT', tone: 'positive' })
    expect(formatPnl('-0.001')).toEqual({ text: '−< 0,01 USDT', tone: 'negative' })
    expect([formatUsdt('0.001'), formatUsdt('-0.001')]).toEqual(['< 0,01 USDT', '−< 0,01 USDT'])
  })

  it.each(['', '  ', 'NaN', 'Infinity', 'unknown'])(
    'does not convert malformed financial input %j to zero',
    (value) => {
      expect(formatPrice(value)).toBe('—')
      expect(formatUsdt(value)).toBe('—')
      expect(formatPnl(value)).toEqual({ text: '—', tone: 'neutral' })
    },
  )
})
