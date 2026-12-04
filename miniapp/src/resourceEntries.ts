import { api, type AuthContext } from './api'
import type {
  AccountBuilderDTO, DashboardDTO, NotificationSettingsDTO, PositionPageDTO,
  RiskDTO, RiskPreviewDTO, StatusDTO,
} from './types'

export const RESOURCE_KEYS = [
  'dashboard', 'positions', 'risk', 'riskPreview', 'notifications', 'status', 'accountBuilder',
] as const

export type ResourceKey = (typeof RESOURCE_KEYS)[number]
export type ReadStrength = 'weak' | 'strong'

export interface ResourceValues {
  dashboard: DashboardDTO; positions: PositionPageDTO; risk: RiskDTO; riskPreview: RiskPreviewDTO
  notifications: NotificationSettingsDTO; status: StatusDTO; accountBuilder: AccountBuilderDTO
}

export const HOME_REVALIDATE_MS = 30_000
export const ACTIVITY_REVALIDATE_MS = 60_000

export const PULL_REFRESH_KEYS: readonly ResourceKey[] = [
  'dashboard', 'positions', 'risk', 'riskPreview', 'notifications', 'status',
]

export const RESOURCE_TTL_MS: Record<ResourceKey, number> = {
  dashboard: HOME_REVALIDATE_MS, positions: HOME_REVALIDATE_MS, risk: ACTIVITY_REVALIDATE_MS,
  riskPreview: HOME_REVALIDATE_MS, notifications: HOME_REVALIDATE_MS, status: HOME_REVALIDATE_MS,
  accountBuilder: HOME_REVALIDATE_MS,
}

export const LIVE_ALLOWED_KEYS = new Set<ResourceKey>(RESOURCE_KEYS)

export const RESOURCE_READERS: {
  [K in ResourceKey]: (auth: AuthContext, strong: boolean, signal: AbortSignal) => Promise<ResourceValues[K]>
} = {
  dashboard: (auth, strong, signal) => api.dashboard(auth, strong, { signal }),
  positions: (auth, strong, signal) => api.positions(auth, strong, { signal }),
  riskPreview: (auth, _s, signal) => api.riskPreview(auth, { signal }),
  risk: (auth, _s, signal) => api.risk(auth, { signal }),
  notifications: (auth, _s, signal) => api.notifications(auth, { signal }),
  status: (auth, strong, signal) => api.status(auth, strong, { signal }),
  accountBuilder: (auth, strong, signal) => api.accountBuilder(auth, strong, { signal }),
}

export interface ResourceSnapshot<T> {
  data: T | null; receivedAt: number; stale: boolean; quoteStale: boolean
  inflight: boolean; error: string | null; errorRevision: number; revision: number; strength: ReadStrength | null
}

export interface Flight<T> {
  token: number; invalidationAtStart: number; stateInvalidationAtStart: number
  strength: ReadStrength; controller: AbortController; promise: Promise<T>
}

export interface LiveInvalidationBoundary {
  invalidationRevision: number; source: string | null; capturedAt: string | null
}

export interface Entry<T> {
  data: T | null; receivedAt: number; invalidationRevision: number; stateInvalidationRevision: number
  dataInvalidationRevision: number; dataStateInvalidationRevision: number; generation: number
  barrierGeneration: number; hardBarrierGeneration: number; publishedGeneration: number
  latestLiveBoundary: LiveInvalidationBoundary | null; weak: Flight<T> | null; strong: Flight<T> | null
  error: string | null; errorRevision: number; revision: number; strength: ReadStrength | null
  snapshot: ResourceSnapshot<T>; listeners: Set<() => void>
}

export function emptyEntry<T>(): Entry<T> {
  return {
    data: null, receivedAt: 0, invalidationRevision: 0, stateInvalidationRevision: 0,
    dataInvalidationRevision: -1, dataStateInvalidationRevision: -1, generation: 0,
    barrierGeneration: 0, hardBarrierGeneration: 0, publishedGeneration: 0,
    latestLiveBoundary: null, weak: null, strong: null, error: null, errorRevision: 0, revision: 0, strength: null,
    snapshot: { data: null, receivedAt: 0, stale: true, quoteStale: false, inflight: false, error: null, errorRevision: 0, revision: 0, strength: null },
    listeners: new Set(),
  }
}

export function hardFence<T>(entry: Entry<T>, advanceInvalidation = true): void {
  if (advanceInvalidation) {
    entry.invalidationRevision += 1
    entry.dataStateInvalidationRevision = -1
  }
  entry.stateInvalidationRevision += 1
  entry.barrierGeneration = ++entry.generation
  entry.hardBarrierGeneration = entry.barrierGeneration
  entry.latestLiveBoundary = null
}

export function publishEntrySnapshot<T>(entry: Entry<T>): void {
  entry.revision += 1
  const stale = entry.data === null || entry.dataInvalidationRevision !== entry.invalidationRevision
  const quoteStale = stale && entry.data !== null && entry.dataStateInvalidationRevision === entry.stateInvalidationRevision
  entry.snapshot = {
    data: entry.data, receivedAt: entry.receivedAt, stale, quoteStale,
    inflight: entry.weak !== null || entry.strong !== null,
    error: entry.error, errorRevision: entry.errorRevision, revision: entry.revision, strength: entry.strength,
  }
  for (const listener of entry.listeners) listener()
}

export function strongReadCoversLiveBoundary<K extends ResourceKey>(
  key: K,
  entry: Entry<ResourceValues[K]>,
  data: ResourceValues[K],
): boolean {
  const b = entry.latestLiveBoundary
  if (!b || b.source !== 'rest' || b.capturedAt === null || b.invalidationRevision !== entry.invalidationRevision) return false
  if (key !== 'dashboard' && key !== 'positions' && key !== 'status') return false
  return (data as DashboardDTO | PositionPageDTO | StatusDTO).snapshot_captured_at === b.capturedAt
}

export function adjustRefCount<K>(map: Map<K, number>, key: K, active: boolean): void {
  const next = Math.max(0, (map.get(key) ?? 0) + (active ? 1 : -1))
  if (next === 0) map.delete(key)
  else map.set(key, next)
}
