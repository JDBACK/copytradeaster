import { afterEach, expect, it, vi } from 'vitest'
import { api, ApiError } from './api'
import { MiniAppResources } from './resources'
import type { ActivityFeedPage, TradeEventsPage, TradeListPage } from './types'
import { AUTH, deferred, makeActivityFeed, makeTrade } from '../test/fixtures'

const feedQuery = { kind: 'feed', filter: 'all' } as const
const page = (seq: number) => makeActivityFeed({ high_water: seq, latest_seq: seq })
const evt = (ref: string, tradeRef: string | null = 'trade') => ({
  event_ref: ref, text: ref, kind: 'OPENED', trade_ref: tradeRef,
  occurred_at: '2026-09-08T00:00:00Z', facts: {},
})

afterEach(() => { vi.restoreAllMocks(); vi.useRealTimers() })

it('auto-rebases a re-cut page instead of demanding a manual reload', async () => {
  const read = vi.spyOn(api, 'activityFeed')
    .mockResolvedValueOnce({ ...page(1), next_cursor: 'old-cursor' })
    .mockRejectedValueOnce(new ApiError(409, 'history_page_changed', 'revision changed'))
    .mockResolvedValueOnce(page(2))
  const owner = new MiniAppResources(AUTH, 'revision-test')
  await owner.history.load(feedQuery)
  await owner.history.load(feedQuery, 'more')
  await vi.waitFor(() => expect(read).toHaveBeenCalledTimes(3))
  expect(owner.history.get(feedQuery)).toMatchObject({ data: { high_water: 2 }, changed: false, error: null })
  owner.dispose()
})

it('reports a failed visible revalidation instead of resolving early', async () => {
  const owner = new MiniAppResources(AUTH, 'revalidate-failure')
  const read = vi.spyOn(api, 'activityFeed').mockRejectedValue(new ApiError(0, 'network_error', 'down'))
  const unsub = owner.history.subscribe(feedQuery, () => {})

  await expect(owner.history.revalidateActive()).resolves.toBeUndefined()
  expect(read).not.toHaveBeenCalled()

  owner.history.setActive(feedQuery, true)
  await expect(owner.history.revalidateActive()).rejects.toThrow('history refresh failed')
  expect(read).toHaveBeenCalledTimes(1)
  owner.history.setActive(feedQuery, false)
  unsub()
  owner.dispose()
})

it('retries the failed events cursor without dropping previous pages or moving the fills cursor', async () => {
  const first: TradeEventsPage = {
    events: [evt('a')], fills: [], next_cursor: null, fills_cursor: null, events_cursor: null,
    next_fills_cursor: 'fills-1', next_events_cursor: 'events-1',
  }
  const read = vi.spyOn(api, 'tradeEvents')
    .mockResolvedValueOnce(first)
    .mockRejectedValueOnce(new ApiError(0, 'network_error', 'lost'))
    .mockResolvedValueOnce({ ...first, events: [evt('b')], next_events_cursor: null, next_fills_cursor: 'must-not-replace' })
  const owner = new MiniAppResources(AUTH, 'retry-test')
  const q = { kind: 'events', tradeRef: 'trade' } as const
  await owner.history.load(q)
  await owner.history.load(q, 'events')
  expect(owner.history.get(q).data?.events.map((i) => i.event_ref)).toEqual(['a'])
  await owner.history.retry(q)
  expect(read.mock.calls[2]?.[2]).toEqual({ fills_cursor: null, events_cursor: 'events-1' })
  expect(owner.history.get(q).data?.events.map((i) => i.event_ref)).toEqual(['a', 'b'])
  expect(owner.history.get(q).data?.next_fills_cursor).toBe('fills-1')
  expect(owner.history.get(q).error).toBeNull()
  owner.dispose()
})

it('evicts older inactive filters while retaining a mounted Back target', async () => {
  vi.useFakeTimers()
  vi.setSystemTime(new Date('2026-09-08T00:00:00Z'))
  const read = vi.spyOn(api, 'trades').mockResolvedValue({
    items: [], next_cursor: null, as_of: null, coverage_from: null, coverage_complete: false,
  })
  const owner = new MiniAppResources(AUTH, 'bounded-lists')
  const q = (symbol: string) => ({ kind: 'trades', period: 'all', symbol } as const)
  const unsub = owner.history.subscribe(q('BACK'), () => {})
  await owner.history.load(q('BACK'))
  for (const s of ['A', 'B', 'C', 'D']) {
    vi.advanceTimersByTime(1)
    await owner.history.load(q(s))
  }
  read.mockClear()
  for (const s of ['BACK', 'B', 'C', 'D']) await owner.history.load(q(s))
  expect(read).not.toHaveBeenCalled()
  await owner.history.load(q('A'))
  expect(read).toHaveBeenCalledTimes(1)
  unsub()
  owner.dispose()
})

it('keeps a large active slice intact and evicts it as a whole after release', async () => {
  const items = Array.from({ length: 101 }, (_, i) => evt(String(i), null))
  const read = vi.spyOn(api, 'activityFeed').mockResolvedValue({ ...page(101), items })
  const owner = new MiniAppResources(AUTH, 'large-feed')
  const unsub = owner.history.subscribe(feedQuery, () => {})
  await owner.history.load(feedQuery)
  expect(owner.history.get(feedQuery).data?.items).toHaveLength(101)
  unsub()
  await Promise.resolve()
  await owner.history.load(feedQuery)
  expect(read).toHaveBeenCalledTimes(2)
  owner.dispose()
})

it('keeps a continuation while the page holds and adopts it silently when it moves', async () => {
  const first: TradeListPage = {
    items: [makeTrade({ trade_ref: 'a' })], next_cursor: 'c1',
    as_of: null, coverage_from: null, coverage_complete: false,
  }
  vi.spyOn(api, 'trades')
    .mockResolvedValueOnce(first)
    .mockResolvedValueOnce({ ...first, items: [makeTrade({ trade_ref: 'a' }), makeTrade({ trade_ref: 'b' })], next_cursor: 'c2' })
    .mockResolvedValueOnce(first)
    .mockResolvedValue({ ...first, items: [makeTrade({ trade_ref: 'new' })], next_cursor: null })
  const owner = new MiniAppResources(AUTH, 'trade-pages')
  const q = { kind: 'trades', period: 'all' } as const
  await owner.history.load(q)
  await owner.history.load(q, 'more')
  owner.history.invalidate()
  await owner.history.load(q)
  expect(owner.history.get(q).data?.items.map((i) => i.trade_ref)).toEqual(['a', 'b'])
  expect(owner.history.get(q).data?.next_cursor).toBe('c2')
  owner.history.invalidate()
  await owner.history.load(q)
  expect(owner.history.get(q).data?.items.map((i) => i.trade_ref)).toEqual(['new'])
  expect(owner.history.get(q)).toMatchObject({ data: { next_cursor: null }, changed: false, error: null })
  owner.dispose()
})

it('preserves appended detail events on a TTL probe and adopts a corrected first page silently', async () => {
  const first: TradeEventsPage = {
    events: [evt('a')], fills: [], next_cursor: null, fills_cursor: null, events_cursor: null,
    next_fills_cursor: 'f1', next_events_cursor: 'e1',
  }
  const read = vi.spyOn(api, 'tradeEvents')
    .mockResolvedValueOnce(first)
    .mockResolvedValueOnce({ ...first, events: [evt('b')], next_events_cursor: 'e2' })
    .mockResolvedValueOnce(first)
    .mockResolvedValueOnce({ ...first, events: [evt('corrected')] })
  const owner = new MiniAppResources(AUTH, 'ttl-pages')
  const q = { kind: 'events', tradeRef: 'trade' } as const
  await owner.history.load(q)
  await owner.history.load(q, 'events')
  owner.history.invalidate()
  await owner.history.load(q)
  expect(owner.history.get(q).data?.events.map((i) => i.event_ref)).toEqual(['a', 'b'])
  expect(owner.history.get(q)).toMatchObject({ data: { next_events_cursor: 'e2' }, changed: false })
  owner.history.invalidate()
  await owner.history.load(q)
  expect(owner.history.get(q)).toMatchObject({ changed: false, error: null })
  expect(owner.history.get(q).data?.events.map((i) => i.event_ref)).toEqual(['corrected'])
  expect(read).toHaveBeenCalledTimes(4)
  owner.dispose()
})

it('keeps the Activity freshness floor at sixty seconds', async () => {
  vi.useFakeTimers()
  vi.setSystemTime(new Date('2026-09-08T00:00:00Z'))
  const read = vi.spyOn(api, 'activityFeed').mockResolvedValue(page(1))
  const owner = new MiniAppResources(AUTH, 'history-ttl')
  await owner.history.load(feedQuery)
  vi.advanceTimersByTime(35_000)
  await owner.history.load(feedQuery)
  expect(read).toHaveBeenCalledTimes(1)
  vi.advanceTimersByTime(30_000)
  await owner.history.load(feedQuery)
  expect(read).toHaveBeenCalledTimes(2)
  owner.dispose()
})

it('fences pre-invalidation responses and joins one requested follow-up', async () => {
  const gate1 = deferred<ActivityFeedPage>()
  const read = vi.spyOn(api, 'activityFeed').mockReturnValueOnce(gate1.promise).mockResolvedValueOnce(page(2))
  const owner = new MiniAppResources(AUTH, 'history-test')
  const first = owner.history.load(feedQuery)
  owner.history.invalidate()
  const second = owner.history.load(feedQuery)
  const third = owner.history.load(feedQuery)
  gate1.resolve(page(1))
  await Promise.all([first, second, third])
  expect(read).toHaveBeenCalledTimes(2)
  expect(owner.history.get(feedQuery).data?.high_water).toBe(2)
  owner.dispose()
})

it('keeps an invalidated inactive read stale without starting a hidden follow-up', async () => {
  const gate = deferred<ActivityFeedPage>()
  const read = vi.spyOn(api, 'activityFeed').mockReturnValueOnce(gate.promise)
  const owner = new MiniAppResources(AUTH, 'history-test-2')
  const p = owner.history.load(feedQuery)
  owner.history.invalidate()
  gate.resolve(page(1))
  await p
  expect(read).toHaveBeenCalledTimes(1)
  expect(owner.history.get(feedQuery)).toMatchObject({ data: null, receivedAt: 0 })
  owner.dispose()
})
