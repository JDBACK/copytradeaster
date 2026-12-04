import { ApiError, errorCodeOf, isAuthError, type AuthContext } from './api'
import { HistoryResources } from './historyResources'
import { isTerminalScopeError, MiniAppLiveSession, type LiveSnapshot, type LiveUpdate } from './live'
import {
  MutationLockStore, mutationResourceKey,
  type MutationKey, type MutationLockState, type MutationUnknownReason,
} from './mutationLocks'
import {
  adjustRefCount, emptyEntry, hardFence, LIVE_ALLOWED_KEYS, publishEntrySnapshot, PULL_REFRESH_KEYS,
  RESOURCE_KEYS, RESOURCE_READERS, RESOURCE_TTL_MS, strongReadCoversLiveBoundary,
  type Entry, type Flight, type ReadStrength, type ResourceKey, type ResourceSnapshot, type ResourceValues,
} from './resourceEntries'

export type { MutationKey, MutationLockState, MutationUnknownReason } from './mutationLocks'
export {
  ACTIVITY_REVALIDATE_MS, HOME_REVALIDATE_MS, RESOURCE_TTL_MS,
  type ReadStrength, type ResourceKey, type ResourceSnapshot, type ResourceValues,
} from './resourceEntries'

const IDLE_LIVE: LiveSnapshot = { health: 'connecting', revision: 0, lastUpdatedAt: 0, retrying: false }

export class MiniAppResources {
  readonly scope: string
  readonly history: HistoryResources
  private readonly auth: AuthContext
  private readonly onInvalidSession?: () => void
  private readonly onLiveRevoked?: () => void
  private invalidSessionReported = false
  private liveRevokedReported = false
  private disposed = false
  private live: MiniAppLiveSession | null = null
  private readonly locks = new MutationLockStore()
  private readonly activeConsumers = new Map<ResourceKey, number>()
  private readonly entries = Object.fromEntries(RESOURCE_KEYS.map((k) => [k, emptyEntry()])) as {
    [K in ResourceKey]: Entry<ResourceValues[K]>
  }

  constructor(auth: AuthContext, scope: string, onInvalidSession?: () => void, onLiveRevoked?: () => void) {
    this.history = new HistoryResources(auth, this)
    this.auth = auth
    this.scope = scope
    this.onInvalidSession = onInvalidSession
    this.onLiveRevoked = onLiveRevoked
  }

  isDisposed = (): boolean => this.disposed
  liveEnabled = (): boolean => this.live !== null
  getLiveSnapshot = (): LiveSnapshot => this.live?.getSnapshot() ?? IDLE_LIVE
  subscribeLive = (listener: () => void): (() => void) => this.live?.subscribe(listener) ?? (() => {})
  retryLive(): void { this.live?.retryNow() }

  startLive(): void {
    if (this.disposed || this.live) return
    this.live = new MiniAppLiveSession(
      this.auth,
      (e) => this.applyLiveUpdate(e),
      (err) => this.handleLiveSessionError(err),
    )
    this.live.start()
  }

  getSnapshot<K extends ResourceKey>(key: K): ResourceSnapshot<ResourceValues[K]> { return this.entry(key).snapshot }
  peek<K extends ResourceKey>(key: K): ResourceValues[K] | null { return this.entry(key).data }
  hasSubscribers(key: ResourceKey): boolean { return this.entry(key).listeners.size > 0 }
  hasActiveSubscribers(key: ResourceKey): boolean { return (this.activeConsumers.get(key) ?? 0) > 0 }
  setActive(key: ResourceKey, active: boolean): void { adjustRefCount(this.activeConsumers, key, active) }

  subscribe<K extends ResourceKey>(key: K, listener: () => void): () => void {
    const entry = this.entry(key)
    entry.listeners.add(listener)
    return () => {
      entry.listeners.delete(listener)
      if (entry.listeners.size > 0) return
      // Defer last-consumer release one microtask so React StrictMode's remount keeps the shared flight.
      queueMicrotask(() => {
        if (this.disposed || entry.listeners.size > 0 || this.locks.isResourceProtected(key)) return
        this.cancelUnobservedRead(key, 'weak')
        this.cancelUnobservedRead(key, 'strong')
      })
    }
  }

  ensure<K extends ResourceKey>(
    key: K,
    options: { strength?: ReadStrength; maxAgeMs?: number; force?: boolean } = {},
  ): Promise<ResourceValues[K]> {
    if (this.disposed) return Promise.reject(new ApiError(0, 'aborted', 'Resource scope disposed.'))
    const entry = this.entry(key)
    const strength = options.strength ?? 'weak'
    const maxAgeMs = options.maxAgeMs ?? RESOURCE_TTL_MS[key]
    const fresh =
      entry.data !== null &&
      entry.dataInvalidationRevision === entry.invalidationRevision &&
      Date.now() - entry.receivedAt < maxAgeMs &&
      (strength === 'weak' || entry.strength === 'strong')
    if (!options.force && fresh) return Promise.resolve(entry.data as ResourceValues[K])
    if (entry.strong) return entry.strong.promise
    if (strength === 'weak' && entry.weak) return entry.weak.promise
    if (entry.data !== null && entry.dataInvalidationRevision === entry.invalidationRevision) {
      hardFence(entry)
      publishEntrySnapshot(entry)
    }
    return this.startFlight(key, strength)
  }

  refresh<K extends ResourceKey>(key: K, strength: ReadStrength = 'weak'): Promise<ResourceValues[K]> {
    return this.ensure(key, { strength, force: true, maxAgeMs: 0 })
  }

  cancelUnobservedRead(key: ResourceKey, strength: ReadStrength = 'weak'): boolean {
    if (this.disposed) return false
    const entry = this.entry(key)
    const flight = strength === 'strong' ? entry.strong : entry.weak
    if (entry.listeners.size > 0 || !flight) return false
    if (strength === 'strong') entry.strong = null
    else entry.weak = null
    hardFence(entry, false)
    flight.controller.abort('speculative_cancelled')
    publishEntrySnapshot(entry)
    return true
  }

  async refreshCurrent<K extends ResourceKey>(key: K, strength: ReadStrength = 'weak'): Promise<ResourceValues[K]> {
    let data: ResourceValues[K]
    try {
      data = await this.refresh(key, strength)
    } catch (error) {
      const snap = this.getSnapshot(key)
      if (snap.stale && snap.error === null) return this.refresh(key, strength)
      throw error
    }
    return this.getSnapshot(key).stale ? this.refresh(key, strength) : data
  }

  async pullRefresh(): Promise<void> {
    if (this.disposed) return
    const active = PULL_REFRESH_KEYS.filter((k) => this.hasSubscribers(k))
    this.invalidate(active)
    this.retryLive()
    const settled = await Promise.allSettled([
      ...active.map((k) => this.refresh(k, 'strong')),
      this.history.revalidateActive(),
    ])
    if (settled.some((r) => r.status === 'rejected')) throw new Error('pull refresh incomplete')
  }

  invalidate(keys: readonly ResourceKey[]): void {
    if (this.disposed) return
    for (const key of keys) {
      const entry = this.entry(key)
      hardFence(entry)
      publishEntrySnapshot(entry)
    }
  }

  publishConfirmed<K extends ResourceKey>(key: K, data: ResourceValues[K]): void {
    if (this.disposed) return
    const entry = this.entry(key)
    hardFence(entry)
    entry.publishedGeneration = entry.generation
    entry.dataInvalidationRevision = entry.invalidationRevision
    entry.dataStateInvalidationRevision = entry.stateInvalidationRevision
    entry.data = data
    entry.receivedAt = Date.now()
    entry.error = null
    entry.strength = 'strong'
    publishEntrySnapshot(entry)
  }

  private readonly onLockChange = (resourceKey: ResourceKey): void => {
    if (!this.disposed) publishEntrySnapshot(this.entry(resourceKey))
  }

  acquireMutation(key: MutationKey): (() => void) | null {
    return this.disposed ? null : this.locks.acquire(key, this.onLockChange)
  }

  mutationLocked = (key: MutationKey): boolean => this.locks.isLocked(key)
  mutationState = (key: MutationKey): MutationLockState | null => this.locks.state(key)
  mutationUnknownReason = (key: MutationKey): MutationUnknownReason | null => this.locks.unknownReason(key)
  mutationUnknownSinceRevision = (key: MutationKey): number | null => this.locks.unknownSinceRevision(key)

  markMutationUnknown(key: MutationKey, reason: MutationUnknownReason): boolean {
    if (this.disposed) return false
    const sinceRevision = this.entry(mutationResourceKey(key)).snapshot.revision + 1
    return this.locks.markUnknown(key, reason, sinceRevision, this.onLockChange)
  }

  resolveUnknownMutation(key: MutationKey): boolean {
    return !this.disposed && this.locks.resolveUnknown(key, this.onLockChange)
  }

  handleInvalidSessionError(error: unknown): boolean {
    if (!isAuthError(error)) return false
    if (this.disposed) return true
    const notify = !this.invalidSessionReported
    this.invalidSessionReported = true
    this.dispose()
    if (notify) this.onInvalidSession?.()
    return true
  }

  private handleLiveSessionError(error: ApiError): void {
    if (this.handleInvalidSessionError(error) || this.disposed) return
    if (isTerminalScopeError(error) && !this.liveRevokedReported) {
      this.liveRevokedReported = true
      this.onLiveRevoked?.()
    }
  }

  dispose(): void {
    if (this.disposed) return
    this.disposed = true
    this.live?.dispose()
    this.live = null
    this.history.dispose()
    this.locks.clear()
    for (const key of RESOURCE_KEYS) {
      const entry = this.entry(key)
      entry.weak?.controller.abort('scope_disposed')
      entry.strong?.controller.abort('scope_disposed')
      entry.weak = entry.strong = null
      entry.data = entry.error = entry.strength = null
      entry.receivedAt = 0
      hardFence(entry)
      publishEntrySnapshot(entry)
    }
  }

  private startFlight<K extends ResourceKey>(key: K, strength: ReadStrength): Promise<ResourceValues[K]> {
    const entry = this.entry(key)
    const controller = new AbortController()
    const promise = RESOURCE_READERS[key](this.auth, strength === 'strong', controller.signal)
    const flight: Flight<ResourceValues[K]> = {
      token: ++entry.generation,
      invalidationAtStart: entry.invalidationRevision,
      stateInvalidationAtStart: entry.stateInvalidationRevision,
      strength, controller, promise,
    }
    if (strength === 'strong') entry.strong = flight
    else entry.weak = flight
    entry.error = null
    publishEntrySnapshot(entry)
    void promise.then(
      (data) => this.finishFlight(key, flight, data, null),
      (err: unknown) => this.finishFlight(key, flight, null, err),
    )
    return promise
  }

  private finishFlight<K extends ResourceKey>(
    key: K,
    flight: Flight<ResourceValues[K]>,
    data: ResourceValues[K] | null,
    error: unknown,
  ): void {
    const entry = this.entry(key)
    if (entry.weak === flight) entry.weak = null
    if (entry.strong === flight) entry.strong = null
    if (this.disposed) return

    const hardFenced = flight.token < entry.hardBarrierGeneration
    const superseded = flight.token < entry.publishedGeneration
    const invalidated = flight.invalidationAtStart !== entry.invalidationRevision
    const stateInvalidated = flight.stateInvalidationAtStart !== entry.stateInvalidationRevision
    const liveCovered =
      data !== null && flight.strength === 'strong' && invalidated && !hardFenced &&
      strongReadCoversLiveBoundary(key, entry, data)
    const blocked = (flight.token < entry.barrierGeneration && !liveCovered) || superseded || (stateInvalidated && !liveCovered)

    if (error !== null) {
      if (this.handleInvalidSessionError(error)) return
      if (!blocked && !(error instanceof ApiError && error.code === 'aborted')) {
        entry.error = errorCodeOf(error)
        entry.errorRevision += 1
      }
      publishEntrySnapshot(entry)
      return
    }

    if (!blocked && data !== null) {
      const keepStrong =
        flight.strength === 'weak' && entry.strength === 'strong' &&
        entry.dataStateInvalidationRevision === entry.stateInvalidationRevision &&
        flight.stateInvalidationAtStart === entry.stateInvalidationRevision
      entry.data = data
      entry.receivedAt = keepStrong ? entry.receivedAt : Date.now()
      // Stamp invalidationAtStart unless strong read covered the live boundary so mark-price ticks never starve slow readers.
      entry.dataInvalidationRevision = liveCovered ? entry.invalidationRevision : flight.invalidationAtStart
      entry.dataStateInvalidationRevision = entry.stateInvalidationRevision
      entry.publishedGeneration = flight.token
      entry.error = null
      entry.strength = keepStrong ? 'strong' : flight.strength
    }
    publishEntrySnapshot(entry)
    if (key === 'dashboard' && flight.strength === 'strong' && !blocked && !this.entry('positions').strong) {
      this.invalidate(['positions'])
    }
  }

  private entry<K extends ResourceKey>(key: K): Entry<ResourceValues[K]> {
    return this.entries[key] as Entry<ResourceValues[K]>
  }

  private invalidateFromLive(keys: readonly ResourceKey[], event: LiveUpdate): void {
    const stateBoundary = event.source !== 'mark-price'
    for (const key of keys) {
      const entry = this.entry(key)
      entry.invalidationRevision += 1
      if (stateBoundary) {
        entry.stateInvalidationRevision += 1
        entry.barrierGeneration = ++entry.generation
      }
      entry.latestLiveBoundary = {
        invalidationRevision: entry.invalidationRevision,
        source: event.source ?? null,
        capturedAt: event.capturedAt ?? null,
      }
      publishEntrySnapshot(entry)
    }
  }

  private applyLiveUpdate(event: LiveUpdate): void {
    if (this.disposed) return
    const keys = [...new Set(event.resources)].filter((k): k is ResourceKey => LIVE_ALLOWED_KEYS.has(k as ResourceKey))
    if (keys.length) this.invalidateFromLive(keys, event)
    if (event.resources.includes('history')) this.history.liveInvalidate()
    queueMicrotask(() => {
      if (this.disposed) return
      for (const key of keys) {
        if (!this.hasActiveSubscribers(key) || this.locks.isResourceProtected(key)) continue
        void this.ensure(key, { strength: 'weak', force: true, maxAgeMs: 0 }).catch(() => {})
      }
    })
  }
}
