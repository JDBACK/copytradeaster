import { api, ApiError, errorCodeOf, type AuthContext } from './api'
import { adjustRefCount } from './resourceEntries'
import type { MiniAppResources } from './resources'
import type { ActivityFeedPage, ActivityFilter, TradeEventsPage, TradeListPage, TradePeriod, TradeResponseDTO } from './types'

export interface HistoryValues {
  trades: TradeListPage; feed: ActivityFeedPage; detail: TradeResponseDTO; events: TradeEventsPage
}
export type HistoryQuery =
  | { kind: 'trades'; period: TradePeriod; symbol?: string; limit?: number }
  | { kind: 'feed'; filter: ActivityFilter }
  | { kind: 'detail'; tradeRef: string }
  | { kind: 'events'; tradeRef: string }
export interface HistorySnapshot<T> {
  data: T | null; loading: boolean; error: string | null; receivedAt: number; changed: boolean
}

type LoadMode = 'ensure' | 'refresh' | 'more' | 'fills' | 'events'
interface Entry {
  firstPage?: string; failedMode?: LoadMode; flightRevision?: number
  query: HistoryQuery; snapshot: HistorySnapshot<HistoryValues[keyof HistoryValues]>
  listeners: Set<() => void>; pins: number; used: number; generation: number; revision: number
  rebased: boolean; followUp: boolean; controller: AbortController | null; flight: Promise<void> | null
}

export function canonicalHistoryQuery<Q extends HistoryQuery>(query: Q): Q {
  if (query.kind === 'trades') {
    return {
      kind: 'trades', period: query.period,
      ...(query.symbol ? { symbol: query.symbol } : {}),
      ...(query.limit !== undefined ? { limit: query.limit } : {}),
    } as Q
  }
  if (query.kind === 'feed') return { kind: 'feed', filter: query.filter } as Q
  return { kind: query.kind, tradeRef: query.tradeRef } as Q
}

export const historyKey = (query: HistoryQuery): string => JSON.stringify(canonicalHistoryQuery(query))

function merge<T>(old: T[], next: T[], key: keyof T | ((item: T) => string)): T[] {
  const id = (item: T) => (typeof key === 'function' ? key(item) : item[key])
  const seen = new Set(old.map(id))
  return [...old, ...next.filter((item) => !seen.has(id(item)) && Boolean(seen.add(id(item))))]
}

export class HistoryResources {
  private readonly entries = new Map<string, Entry>()
  private readonly activeConsumers = new Map<string, number>()
  private disposed = false
  private readonly auth: AuthContext
  private readonly owner: MiniAppResources

  constructor(auth: AuthContext, owner: MiniAppResources) {
    this.auth = auth
    this.owner = owner
  }

  private entry(query: HistoryQuery): Entry {
    const key = historyKey(query)
    let entry = this.entries.get(key)
    if (!entry) {
      entry = {
        query, snapshot: { data: null, loading: false, error: null, receivedAt: 0, changed: false },
        listeners: new Set(), pins: 0, used: Date.now(), generation: 0, revision: 0,
        followUp: false, rebased: false, controller: null, flight: null,
      }
      this.entries.set(key, entry)
    }
    entry.used = Date.now()
    return entry
  }

  get<Q extends HistoryQuery>(query: Q): HistorySnapshot<HistoryValues[Q['kind']]> {
    return this.entry(query).snapshot as HistorySnapshot<HistoryValues[Q['kind']]>
  }
  hasActiveConsumers(query: HistoryQuery): boolean { return (this.activeConsumers.get(historyKey(query)) ?? 0) > 0 }
  setActive(query: HistoryQuery, active: boolean): void { adjustRefCount(this.activeConsumers, historyKey(query), active) }

  subscribe(query: HistoryQuery, listener: () => void): () => void {
    const entry = this.entry(query)
    entry.listeners.add(listener)
    return () => {
      entry.listeners.delete(listener)
      queueMicrotask(() => {
        if (entry.listeners.size || entry.pins) return
        entry.generation += 1
        entry.controller?.abort()
        entry.controller = null
        entry.flight = null
        this.publish(entry, { loading: false })
        this.prune()
      })
    }
  }

  pin(query: HistoryQuery): () => void {
    const entry = this.entry(query)
    entry.pins += 1
    return () => { entry.pins -= 1; this.prune() }
  }

  private publish(entry: Entry, patch: Partial<Entry['snapshot']>): void {
    entry.snapshot = { ...entry.snapshot, ...patch }
    for (const listener of entry.listeners) listener()
  }

  retry(query: HistoryQuery): Promise<void> {
    const entry = this.entry(query)
    return this.load(query, entry.snapshot.changed ? 'refresh' : (entry.failedMode ?? 'refresh'))
  }

  private async fetchSlice(
    query: HistoryQuery,
    mode: LoadMode,
    entry: Entry,
    signal: AbortSignal,
  ): Promise<{ data: HistoryValues[keyof HistoryValues]; firstPage?: string } | null> {
    const prev = entry.snapshot.data
    const opts = { signal }
    if (query.kind === 'trades' || query.kind === 'feed') {
      const old = prev as (TradeListPage | ActivityFeedPage) | null
      const cursor = mode === 'more' ? old?.next_cursor : null
      if (mode === 'more' && !cursor) return null
      const page = query.kind === 'trades'
        ? await api.trades(this.auth, { period: query.period, symbol: query.symbol || undefined, limit: query.limit ?? 20, cursor }, opts)
        : await api.activityFeed(this.auth, query.filter, cursor, opts)
      const sig = JSON.stringify(page.items)
      if (cursor && old) {
        const items = query.kind === 'trades'
          ? merge((old as TradeListPage).items, (page as TradeListPage).items, 'trade_ref')
          : merge((old as ActivityFeedPage).items, (page as ActivityFeedPage).items, 'event_ref')
        return { data: { ...page, items } as TradeListPage | ActivityFeedPage }
      }
      if (old && entry.firstPage === sig) {
        return { data: query.kind === 'feed' ? { ...(old as ActivityFeedPage), pending: (page as ActivityFeedPage).pending, latest_seq: (page as ActivityFeedPage).latest_seq } : old }
      }
      return { data: page, firstPage: sig }
    }
    if (query.kind === 'detail') return { data: await api.trade(this.auth, query.tradeRef, opts) }
    const old = prev as TradeEventsPage | null
    const moreFills = mode === 'fills' && old?.next_fills_cursor
    const moreEvents = mode === 'events' && old?.next_events_cursor
    if ((mode === 'fills' && !moreFills) || (mode === 'events' && !moreEvents)) return null
    const page = await api.tradeEvents(this.auth, query.tradeRef, { fills_cursor: moreFills || null, events_cursor: moreEvents || null }, opts)
    const sig = JSON.stringify([page.fills, page.events])
    if (old && (moreFills || moreEvents)) {
      return {
        data: {
          ...old,
          ...(moreFills ? { fills: merge(old.fills, page.fills, (i) => `${i.trade_id}:${i.role}`), next_fills_cursor: page.next_fills_cursor } : {}),
          ...(moreEvents ? { events: merge(old.events, page.events, 'event_ref'), next_events_cursor: page.next_events_cursor } : {}),
        },
      }
    }
    return old && entry.firstPage === sig ? { data: old } : { data: page, firstPage: sig }
  }

  async load(query: HistoryQuery, mode: LoadMode = 'ensure'): Promise<void> {
    if (this.disposed) return
    const entry = this.entry(query)
    if (entry.snapshot.changed && mode !== 'refresh') return
    if (entry.flight) {
      if (entry.flightRevision !== entry.revision) entry.followUp = true
      return entry.flight
    }
    const ttl = query.kind === 'feed' ? 60_000 : 30_000
    if (mode === 'ensure' && entry.snapshot.data && entry.snapshot.receivedAt > 0 && Date.now() - entry.snapshot.receivedAt < ttl) return

    const controller = new AbortController()
    entry.controller = controller
    const gen = ++entry.generation
    const rev = entry.revision
    entry.flightRevision = rev
    entry.followUp = false
    this.publish(entry, { loading: true, error: null })

    entry.flight = (async () => {
      try {
        const fetched = await this.fetchSlice(query, mode, entry, controller.signal)
        if (!fetched || this.disposed || gen !== entry.generation || rev !== entry.revision) return
        entry.failedMode = undefined
        entry.rebased = false
        if (fetched.firstPage !== undefined) entry.firstPage = fetched.firstPage
        this.publish(entry, { data: fetched.data, receivedAt: Date.now(), changed: false })
      } catch (error) {
        if (this.owner.handleInvalidSessionError(error)) return
        if (this.disposed || gen !== entry.generation || rev !== entry.revision || (error instanceof ApiError && error.code === 'aborted')) return
        const code = errorCodeOf(error)
        if (code === 'history_page_changed' && !entry.rebased) {
          entry.rebased = true
          entry.failedMode = entry.firstPage = undefined
          setTimeout(() => { if (!this.disposed && entry.revision === rev) void this.load(query, 'refresh') }, 0)
          return
        }
        entry.failedMode = mode
        this.publish(entry, { error: code, changed: code === 'history_page_changed', ...(code === 'trade_unavailable' ? { data: null } : {}) })
      } finally {
        if (gen === entry.generation) {
          entry.flight = entry.controller = null
          this.publish(entry, { loading: false })
          this.prune()
          if (!this.disposed && rev !== entry.revision && entry.followUp) await this.load(query, 'refresh')
        }
      }
    })()
    return entry.flight
  }

  invalidate(): void {
    if (this.disposed) return
    for (const entry of this.entries.values()) { entry.revision += 1; this.publish(entry, { receivedAt: 0 }) }
  }

  liveInvalidate(): void { void this.revalidateActive().catch(() => {}) }

  async revalidateActive(): Promise<void> {
    if (this.disposed) return
    const watched: Entry[] = []
    const pending: Promise<void>[] = []
    for (const entry of this.entries.values()) {
      entry.revision += 1
      this.publish(entry, { receivedAt: 0 })
      if (!this.hasActiveConsumers(entry.query)) continue
      watched.push(entry)
      pending.push(this.load(entry.query, 'refresh'))
    }
    await Promise.all(pending)
    if (watched.some((e) => e.snapshot.error !== null)) throw new Error('history refresh failed')
  }

  dispose(): void {
    this.disposed = true
    for (const entry of this.entries.values()) {
      entry.generation += 1
      entry.controller?.abort()
      this.publish(entry, { data: null, loading: false, error: null })
    }
    this.entries.clear()
  }

  private prune(): void {
    const inactive = [...this.entries.entries()]
      .filter(([, e]) => !e.listeners.size && !e.pins && !e.flight)
      .sort((a, b) => b[1].used - a[1].used)
    let lists = 0
    let details = 0
    for (const [key, entry] of inactive) {
      const list = entry.query.kind === 'trades' || entry.query.kind === 'feed'
      const oversized = list && entry.snapshot.data && 'items' in entry.snapshot.data && entry.snapshot.data.items.length > 100
      if ((list ? ++lists > 3 : ++details > 10) || oversized) this.entries.delete(key)
    }
  }
}
