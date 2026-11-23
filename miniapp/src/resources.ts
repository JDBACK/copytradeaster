/** Session-scoped server DTO owner for S2 (§19).
 *
 * This is intentionally small and fixed to the Mini App resources we share
 * across screen lifetimes. It is not a generic client cache: no persistence,
 * no localStorage, no secrets, no wallet/signature/confirmation state.
 */

import { HistoryResources } from './historyResources'
import { api, ApiError, type AuthContext } from './api'
import { MiniAppLiveSession, type LiveSnapshot, type LiveUpdate } from './live'
import {
  MutationLockStore,
  mutationResourceKey,
  type MutationKey,
  type MutationLockState,
  type MutationUnknownReason,
} from './mutationLocks'
import type {
  AccountBuilderDTO,
  DashboardDTO,
  NotificationSettingsDTO,
  PositionPageDTO,
  RiskDTO,
  RiskPreviewDTO,
  StatusDTO,
} from './types'

export type { MutationKey, MutationLockState, MutationUnknownReason } from './mutationLocks'

export type ResourceKey =
  | 'dashboard'
  | 'positions'
  | 'risk'
  | 'riskPreview'
  | 'notifications'
  | 'status'
  | 'accountBuilder'

export interface ResourceValues {
  dashboard: DashboardDTO
  positions: PositionPageDTO
  risk: RiskDTO
  riskPreview: RiskPreviewDTO
  notifications: NotificationSettingsDTO
  status: StatusDTO
  accountBuilder: AccountBuilderDTO
}

export type ReadStrength = 'weak' | 'strong'

export const HOME_REVALIDATE_MS = 30_000
export const ACTIVITY_REVALIDATE_MS = 60_000

/** Screens a pull-down refresh re-reads. ``accountBuilder`` is deliberately
 * absent: re-verifying Agent permissions is a signed security action with its
 * own explicit control, not a data freshness read. */
const PULL_REFRESH_KEYS: readonly ResourceKey[] = [
  'dashboard',
  'positions',
  'risk',
  'riskPreview',
  'notifications',
  'status',
]

export const RESOURCE_TTL_MS: Record<ResourceKey, number> = {
  dashboard: HOME_REVALIDATE_MS,
  positions: HOME_REVALIDATE_MS,
  risk: ACTIVITY_REVALIDATE_MS,
  riskPreview: HOME_REVALIDATE_MS,
  notifications: HOME_REVALIDATE_MS,
  status: HOME_REVALIDATE_MS,
  accountBuilder: HOME_REVALIDATE_MS,
}

const LIVE_ALLOWED_KEYS = new Set<ResourceKey>([
  'dashboard',
  'positions',
  'risk',
  'riskPreview',
  'notifications',
  'status',
  'accountBuilder',
])

const RESOURCE_READERS: {
  [K in ResourceKey]: (auth: AuthContext, strong: boolean, signal: AbortSignal) => Promise<ResourceValues[K]>
} = {
  dashboard: (auth, strong, signal) => api.dashboard(auth, strong, { signal }),
  positions: (auth, strong, signal) => api.positions(auth, strong, { signal }),
  riskPreview: (auth, _strong, signal) => api.riskPreview(auth, { signal }),
  risk: (auth, _strong, signal) => api.risk(auth, { signal }),
  notifications: (auth, _strong, signal) => api.notifications(auth, { signal }),
  status: (auth, strong, signal) => api.status(auth, strong, { signal }),
  accountBuilder: (auth, strong, signal) => api.accountBuilder(auth, strong, { signal }),
}

const IDLE_LIVE_SNAPSHOT: LiveSnapshot = {
  health: 'connecting',
  revision: 0,
  lastUpdatedAt: 0,
  retrying: false,
}

export interface ResourceSnapshot<T> {
  data: T | null
  receivedAt: number
  stale: boolean
  /** True when staleness comes only from presentation mark-price ticks (no
   * state boundary since the cached read), so screens never escalate it to a
   * strong REST refresh that collides with refresh_cooldown_s. */
  quoteStale: boolean
  inflight: boolean
  error: string | null
  revision: number
  /** Strength of the latest accepted read; confirmed mutation publications are strong. */
  strength: ReadStrength | null
}

interface Flight<T> {
  token: number
  invalidationAtStart: number
  stateInvalidationAtStart: number
  strength: ReadStrength
  controller: AbortController
  promise: Promise<T>
}

interface LiveInvalidationBoundary {
  invalidationRevision: number
  source: string | null
  capturedAt: string | null
}

interface Entry<T> {
  data: T | null
  receivedAt: number
  invalidationRevision: number
  /** Revision advanced by state boundaries only: a public quote tick marks the
   * DTO stale but never discards a read that is already in flight, so a client
   * slower than the quote cadence still converges on fresh marks. */
  stateInvalidationRevision: number
  dataInvalidationRevision: number
  dataStateInvalidationRevision: number
  generation: number
  barrierGeneration: number
  /** Latest non-live fence. A matching REST live publication may cover its
   * own live barrier, but it must never cover mutation/local/scope fences. */
  hardBarrierGeneration: number
  publishedGeneration: number
  latestLiveBoundary: LiveInvalidationBoundary | null
  weak: Flight<T> | null
  strong: Flight<T> | null
  error: string | null
  revision: number
  strength: ReadStrength | null
  snapshot: ResourceSnapshot<T>
  listeners: Set<() => void>
}

function emptyEntry<T>(): Entry<T> {
  const snapshot: ResourceSnapshot<T> = {
    data: null,
    receivedAt: 0,
    stale: true,
    quoteStale: false,
    inflight: false,
    error: null,
    revision: 0,
    strength: null,
  }
  return {
    data: null,
    receivedAt: 0,
    invalidationRevision: 0,
    stateInvalidationRevision: 0,
    dataInvalidationRevision: -1,
    dataStateInvalidationRevision: -1,
    generation: 0,
    barrierGeneration: 0,
    hardBarrierGeneration: 0,
    publishedGeneration: 0,
    latestLiveBoundary: null,
    weak: null,
    strong: null,
    error: null,
    revision: 0,
    strength: null,
    snapshot,
    listeners: new Set(),
  }
}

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
  /** Visible consumers per key: hidden keep-alive tabs stay subscribed but are
   * not live consumers, so their resources are not re-read on every event. */
  private readonly activeConsumers = new Map<ResourceKey, number>()
  private readonly entries: { [K in ResourceKey]: Entry<ResourceValues[K]> } = {
    dashboard: emptyEntry<DashboardDTO>(),
    positions: emptyEntry<PositionPageDTO>(),
    risk: emptyEntry<RiskDTO>(),
    riskPreview: emptyEntry<RiskPreviewDTO>(),
    notifications: emptyEntry<NotificationSettingsDTO>(),
    status: emptyEntry<StatusDTO>(),
    accountBuilder: emptyEntry<AccountBuilderDTO>(),
  }

  constructor(
    auth: AuthContext,
    scope: string,
    onInvalidSession?: () => void,
    onLiveRevoked?: () => void,
  ) {
    this.history = new HistoryResources(auth, this)
    this.auth = auth
    this.scope = scope
    this.onInvalidSession = onInvalidSession
    this.onLiveRevoked = onLiveRevoked
  }

  isDisposed(): boolean {
    return this.disposed
  }

  startLive(): void {
    if (this.disposed || this.live) return
    this.live = new MiniAppLiveSession(
      this.auth,
      (event) => this.applyLiveUpdate(event),
      (error) => this.handleLiveSessionError(error),
    )
    this.live.start()
  }

  liveEnabled(): boolean {
    return this.live !== null
  }

  getLiveSnapshot = (): LiveSnapshot => this.live?.getSnapshot() ?? IDLE_LIVE_SNAPSHOT

  subscribeLive = (listener: () => void): (() => void) =>
    this.live?.subscribe(listener) ?? (() => {})

  retryLive(): void {
    this.live?.retryNow()
  }

  getSnapshot<K extends ResourceKey>(key: K): ResourceSnapshot<ResourceValues[K]> {
    return this.entry(key).snapshot
  }

  peek<K extends ResourceKey>(key: K): ResourceValues[K] | null {
    return this.entry(key).data
  }

  hasSubscribers(key: ResourceKey): boolean {
    return this.entry(key).listeners.size > 0
  }

  hasActiveSubscribers(key: ResourceKey): boolean {
    return (this.activeConsumers.get(key) ?? 0) > 0
  }

  /** Register or unregister one visible consumer of a key (refcounted). */
  setActive(key: ResourceKey, active: boolean): void {
    const current = this.activeConsumers.get(key) ?? 0
    const next = Math.max(0, current + (active ? 1 : -1))
    if (next === 0) this.activeConsumers.delete(key)
    else this.activeConsumers.set(key, next)
  }

  subscribe<K extends ResourceKey>(key: K, listener: () => void): () => void {
    const entry = this.entry(key)
    entry.listeners.add(listener)
    return () => {
      entry.listeners.delete(listener)
      if (entry.listeners.size > 0) return
      // React StrictMode performs a synthetic unsubscribe/resubscribe. Defer
      // last-consumer release one microtask so the replacement subscription can
      // retain the shared flight. Mutation reconciliation is owner work rather
      // than screen work and intentionally survives Back/remount.
      queueMicrotask(() => {
        if (this.disposed || entry.listeners.size > 0 || this.locks.isResourceProtected(key)) return
        this.cancelUnobservedRead(key, 'weak')
        this.cancelUnobservedRead(key, 'strong')
      })
    }
  }

  /** Cached read with typed weak/strong single-flight semantics. */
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

    // A strong flight satisfies both readers; a strong request never joins a
    // weak flight because refresh=true may perform signed/network verification.
    if (entry.strong) return entry.strong.promise
    if (strength === 'weak' && entry.weak) return entry.weak.promise
    if (entry.data !== null && entry.dataInvalidationRevision === entry.invalidationRevision) {
      // Once a cached DTO is known to require a read (TTL, stronger evidence,
      // or explicit refresh), it must stop presenting as fresh while that read
      // is pending. Keep the data visible, but advance the invalidation fence
      // synchronously before the request starts.
      entry.invalidationRevision += 1
      entry.stateInvalidationRevision += 1
      entry.dataStateInvalidationRevision = -1
      entry.barrierGeneration = ++entry.generation
      entry.hardBarrierGeneration = entry.barrierGeneration
      entry.latestLiveBoundary = null
      this.publishSnapshot(entry)
    }
    return this.startFlight(key, strength)
  }

  refresh<K extends ResourceKey>(key: K, strength: ReadStrength = 'weak'): Promise<ResourceValues[K]> {
    return this.ensure(key, { strength, force: true, maxAgeMs: 0 })
  }

  /** Cancel speculative owner work only while nobody is subscribed to it.
   * Real screen consumers always win over prefetch cancellation. */
  cancelUnobservedRead(key: ResourceKey, strength: ReadStrength = 'weak'): boolean {
    if (this.disposed) return false
    const entry = this.entry(key)
    if (entry.listeners.size > 0) return false
    const flight = strength === 'strong' ? entry.strong : entry.weak
    if (!flight) return false
    if (strength === 'strong') entry.strong = null
    else entry.weak = null
    // Cancellation is also a publication fence: a test double or unusual
    // WebView body implementation may ignore AbortSignal and resolve late.
    entry.stateInvalidationRevision += 1
    entry.barrierGeneration = ++entry.generation
    entry.hardBarrierGeneration = entry.barrierGeneration
    entry.latestLiveBoundary = null
    flight.controller.abort('speculative_cancelled')
    this.publishSnapshot(entry)
    return true
  }

  /** Await the current invalidation revision, performing at most one follow-up
   * when the first await joined a request that predates an invalidation. */
  async refreshCurrent<K extends ResourceKey>(
    key: K,
    strength: ReadStrength = 'weak',
  ): Promise<ResourceValues[K]> {
    let data: ResourceValues[K]
    try {
      data = await this.refresh(key, strength)
    } catch (error) {
      const snapshot = this.getSnapshot(key)
      // A request admitted before a newer invalidation/mutation may reject
      // after it has already been fenced. finishFlight deliberately does not
      // publish that obsolete error, so stale=true + error=null means the
      // caller still owes exactly one post-boundary read. A current failure
      // publishes snapshot.error and must not be retried automatically.
      if (snapshot.stale && snapshot.error === null) {
        return this.refresh(key, strength)
      }
      throw error
    }
    if (this.getSnapshot(key).stale) data = await this.refresh(key, strength)
    return data
  }

  /** The one explicit user refresh: pull down at the top of the shell. */
  async pullRefresh(): Promise<void> {
    if (this.disposed) return
    const active = PULL_REFRESH_KEYS.filter((key) => this.hasSubscribers(key))
    this.invalidate(active)
    this.retryLive()
    const settled = await Promise.allSettled([
      ...active.map((key) => this.refresh(key, 'strong')),
      this.history.revalidateActive(),
    ])
    if (settled.some((result) => result.status === 'rejected')) {
      throw new Error('pull refresh incomplete')
    }
  }

  /** Mark dependent DTOs suspect and fence every read that started before it. */
  invalidate(keys: readonly ResourceKey[]): void {
    if (this.disposed) return
    for (const key of keys) {
      const entry = this.entry(key)
      entry.invalidationRevision += 1
      entry.stateInvalidationRevision += 1
      entry.dataStateInvalidationRevision = -1
      entry.barrierGeneration = ++entry.generation
      entry.hardBarrierGeneration = entry.barrierGeneration
      entry.latestLiveBoundary = null
      this.publishSnapshot(entry)
    }
  }

  /** Publish a server-confirmed mutation response and reject pre-mutation reads. */
  publishConfirmed<K extends ResourceKey>(key: K, data: ResourceValues[K]): void {
    if (this.disposed) return
    const entry = this.entry(key)
    entry.invalidationRevision += 1
    entry.stateInvalidationRevision += 1
    const generation = ++entry.generation
    entry.barrierGeneration = generation
    entry.hardBarrierGeneration = generation
    entry.publishedGeneration = generation
    entry.latestLiveBoundary = null
    entry.dataInvalidationRevision = entry.invalidationRevision
    entry.dataStateInvalidationRevision = entry.stateInvalidationRevision
    entry.data = data
    entry.receivedAt = Date.now()
    entry.error = null
    entry.strength = 'strong'
    this.publishSnapshot(entry)
  }

  /** Session-lifetime mutation lock. The release survives nested unmount/Back. */
  acquireMutation(key: MutationKey): (() => void) | null {
    if (this.disposed) return null
    return this.locks.acquire(key, (resourceKey) => {
      if (!this.disposed) this.publishSnapshot(this.entry(resourceKey))
    })
  }

  mutationLocked(key: MutationKey): boolean {
    return this.locks.isLocked(key)
  }

  mutationState(key: MutationKey): MutationLockState | null {
    return this.locks.state(key)
  }

  mutationUnknownReason(key: MutationKey): MutationUnknownReason | null {
    return this.locks.unknownReason(key)
  }

  mutationUnknownSinceRevision(key: MutationKey): number | null {
    return this.locks.unknownSinceRevision(key)
  }

  /** Retain a mutation whose transport outcome and reconciliation are both unknown. */
  markMutationUnknown(key: MutationKey, reason: MutationUnknownReason): boolean {
    if (this.disposed) return false
    const resourceKey = mutationResourceKey(key)
    // notifyMutationLock below advances this snapshot once. Record that exact
    // boundary so only evidence published afterwards can resolve the unknown.
    const sinceRevision = this.entry(resourceKey).snapshot.revision + 1
    return this.locks.markUnknown(key, reason, sinceRevision, (target) => {
      if (!this.disposed) this.publishSnapshot(this.entry(target))
    })
  }

  /** Authoritative reconciliation may clear retained uncertainty, never an active flight. */
  resolveUnknownMutation(key: MutationKey): boolean {
    if (this.disposed) return false
    return this.locks.resolveUnknown(key, (target) => {
      if (!this.disposed) this.publishSnapshot(this.entry(target))
    })
  }

  /**
   * Route a transport error through the same hard session boundary used by
   * resource-owned reads. Direct screen reads (Activity in S2) call this so a
   * 401/invalid_session cannot remain a local screen error. The notification is
   * idempotent for the lifetime of this owner.
   */
  handleInvalidSessionError(error: unknown): boolean {
    if (
      !(error instanceof ApiError) ||
      (error.status !== 401 && error.code !== 'invalid_session')
    ) {
      return false
    }
    if (this.disposed) return true
    const notify = !this.invalidSessionReported
    this.invalidSessionReported = true
    this.dispose()
    if (notify) this.onInvalidSession?.()
    return true
  }

  private handleLiveSessionError(error: ApiError): void {
    if (this.handleInvalidSessionError(error)) return
    if (this.disposed) return
    if (
      error.status === 403 ||
      error.code === 'live_scope_unavailable' ||
      error.code === 'not_authorized' ||
      error.code === 'forbidden'
    ) {
      if (!this.liveRevokedReported) {
        this.liveRevokedReported = true
        this.onLiveRevoked?.()
      }
    }
  }

  /** Hard scope boundary: abort all reads and make late publications impossible. */
  dispose(): void {
    if (this.disposed) return
    this.disposed = true
    this.live?.dispose()
    this.live = null
    this.history.dispose()
    this.locks.clear()
    for (const key of Object.keys(this.entries) as ResourceKey[]) {
      const entry = this.entry(key)
      entry.weak?.controller.abort('scope_disposed')
      entry.strong?.controller.abort('scope_disposed')
      entry.weak = null
      entry.strong = null
      entry.data = null
      entry.error = null
      entry.receivedAt = 0
      entry.strength = null
      entry.invalidationRevision += 1
      entry.stateInvalidationRevision += 1
      entry.dataStateInvalidationRevision = -1
      entry.barrierGeneration = ++entry.generation
      entry.hardBarrierGeneration = entry.barrierGeneration
      entry.latestLiveBoundary = null
      this.publishSnapshot(entry)
    }
  }

  private startFlight<K extends ResourceKey>(key: K, strength: ReadStrength): Promise<ResourceValues[K]> {
    const entry = this.entry(key)
    const controller = new AbortController()
    const token = ++entry.generation
    const invalidationAtStart = entry.invalidationRevision
    const stateInvalidationAtStart = entry.stateInvalidationRevision
    const promise = RESOURCE_READERS[key](this.auth, strength === 'strong', controller.signal)
    const flight: Flight<ResourceValues[K]> = {
      token,
      invalidationAtStart,
      stateInvalidationAtStart,
      strength,
      controller,
      promise,
    }
    if (strength === 'strong') entry.strong = flight
    else entry.weak = flight
    entry.error = null
    this.publishSnapshot(entry)

    void promise.then(
      (data) => this.finishFlight(key, flight, data, null),
      (error: unknown) => this.finishFlight(key, flight, null, error),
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
    const invalidatedDuringFlight = flight.invalidationAtStart !== entry.invalidationRevision
    const stateInvalidatedDuringFlight =
      flight.stateInvalidationAtStart !== entry.stateInvalidationRevision
    const liveCovered =
      data !== null &&
      flight.strength === 'strong' &&
      invalidatedDuringFlight &&
      !hardFenced &&
      this.strongReadCoversLiveBoundary(key, data, entry.latestLiveBoundary)
    const fenced = flight.token < entry.barrierGeneration && !liveCovered
    const invalidationBlocksPublication = stateInvalidatedDuringFlight && !liveCovered

    if (error !== null) {
      if (this.handleInvalidSessionError(error)) return
      if (!fenced && !superseded && !invalidationBlocksPublication && !(error instanceof ApiError && error.code === 'aborted')) {
        entry.error = error instanceof ApiError ? error.code : 'network_error'
      }
      this.publishSnapshot(entry)
      return
    }

    if (!fenced && !superseded && !invalidationBlocksPublication && data !== null) {
      const preservesStrongState =
        flight.strength === 'weak' &&
        entry.strength === 'strong' &&
        entry.dataStateInvalidationRevision === entry.stateInvalidationRevision &&
        flight.stateInvalidationAtStart === entry.stateInvalidationRevision
      entry.data = data
      entry.receivedAt = preservesStrongState ? entry.receivedAt : Date.now()
      // Stamp flight.invalidationAtStart unless a strong read explicitly proved
      // it covers the latest live boundary: if a quote tick arrived during this
      // flight, the entry publishes immediately (no starvation) while staying
      // stale so an active consumer performs one trailing read for the new mark.
      entry.dataInvalidationRevision = liveCovered
        ? entry.invalidationRevision
        : flight.invalidationAtStart
      entry.dataStateInvalidationRevision = entry.stateInvalidationRevision
      entry.publishedGeneration = flight.token
      entry.error = null
      entry.strength = preservesStrongState ? 'strong' : flight.strength
    }
    this.publishSnapshot(entry)

    // A real dashboard refresh defines a newer server snapshot. Invalidate
    // positions unless a concurrent strong positions read is already in flight
    // (e.g. during pullRefresh()), which would otherwise hard-fence itself.
    if (
      key === 'dashboard' &&
      flight.strength === 'strong' &&
      !fenced &&
      !superseded &&
      !invalidationBlocksPublication &&
      this.entry('positions').strong === null
    ) {
      this.invalidate(['positions'])
    }
  }

  private entry<K extends ResourceKey>(key: K): Entry<ResourceValues[K]> {
    return this.entries[key] as Entry<ResourceValues[K]>
  }

  private publishSnapshot<T>(entry: Entry<T>): void {
    entry.revision += 1
    const stale = entry.data === null || entry.dataInvalidationRevision !== entry.invalidationRevision
    const quoteStale =
      stale &&
      entry.data !== null &&
      entry.dataStateInvalidationRevision === entry.stateInvalidationRevision
    entry.snapshot = {
      data: entry.data,
      receivedAt: entry.receivedAt,
      stale,
      quoteStale,
      inflight: entry.weak !== null || entry.strong !== null,
      error: entry.error,
      revision: entry.revision,
      strength: entry.strength,
    }
    for (const listener of entry.listeners) listener()
  }

  private strongReadCoversLiveBoundary<K extends ResourceKey>(
    key: K,
    data: ResourceValues[K],
    boundary: LiveInvalidationBoundary | null,
  ): boolean {
    if (
      boundary === null ||
      boundary.source !== 'rest' ||
      boundary.capturedAt === null ||
      boundary.invalidationRevision !== this.entry(key).invalidationRevision
    ) return false
    if (key !== 'dashboard' && key !== 'positions' && key !== 'status') return false
    const snapshotData = data as DashboardDTO | PositionPageDTO | StatusDTO
    return snapshotData.snapshot_captured_at === boundary.capturedAt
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
      this.publishSnapshot(entry)
    }
  }

  private applyLiveUpdate(event: LiveUpdate): void {
    if (this.disposed) return
    const keys = [...new Set(event.resources)].filter(
      (key): key is ResourceKey => LIVE_ALLOWED_KEYS.has(key as ResourceKey),
    )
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
