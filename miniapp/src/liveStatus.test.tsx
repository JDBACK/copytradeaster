import { renderToStaticMarkup } from 'react-dom/server'
import { describe, expect, it, vi } from 'vitest'
import { LiveStatus } from './components/LiveStatus'
import type { LiveHealth } from './live'
import { liveStatusLabel } from './liveStatus'
import type { MiniAppResources } from './resources'

const stubResources = (health: LiveHealth) => ({
  subscribeLive: () => () => {},
  getLiveSnapshot: () => ({ health, revision: 2, lastUpdatedAt: 100_000, retrying: health !== 'live' }),
  retryLive: vi.fn(),
}) as unknown as MiniAppResources

describe('LiveStatus', () => {
  it.each([
    ['live', 1, 1, 'LIVE'],
    ['connecting', 1, 1, 'Подключаем live…'],
    ['reconnecting', 1, 1, 'Восстанавливаем связь…'],
    ['stale', 100_000, 145_000, 'Нет связи · 45 сек назад'],
  ] as const)('liveStatusLabel(%s)', (health, lastUpdatedAt, now, expected) => {
    expect(liveStatusLabel({ health, revision: 1, lastUpdatedAt, retrying: health !== 'live' }, now)).toBe(expected)
  })

  it('stays silent while live or reconnecting', () => {
    expect(renderToStaticMarkup(<LiveStatus resources={stubResources('live')} />)).toBe('')
    expect(renderToStaticMarkup(<LiveStatus resources={stubResources('reconnecting')} />)).toBe('')
  })

  it('announces stale outage without a button and keeps ticking age outside role="status"', () => {
    const html = renderToStaticMarkup(<LiveStatus resources={stubResources('stale')} />)
    expect(html).toContain('Нет связи')
    expect(html).not.toContain('<button')
    const live = html.slice(html.indexOf('role="status"'), html.indexOf('</span>', html.indexOf('role="status"')))
    expect(live).toContain('Нет связи')
    expect(live).not.toContain('назад')
    expect(html).toContain('назад')
  })
})
