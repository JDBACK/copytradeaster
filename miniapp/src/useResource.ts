import { useCallback, useEffect, useMemo, useRef, useSyncExternalStore } from 'react'
import type { AuthContext } from './api'
import type { LiveSnapshot } from './live'
import {
  MiniAppResources,
  RESOURCE_TTL_MS,
  type ReadStrength,
  type ResourceKey,
  type ResourceSnapshot,
  type ResourceValues,
} from './resources'
import { useSelfHeal } from './useSelfHeal'

const RETRY_BACKOFF_MS = 1_000

/** Test/standalone screen adapter. Production passes the App-owned instance.
 * Owned standalone instances are disposed cleanly on real unmount while
 * surviving React 19 StrictMode's synchronous cleanup+remount pass. */
export function useScreenResources(
  provided: MiniAppResources | undefined,
  auth: AuthContext,
): MiniAppResources {
  const resources = useMemo(
    () => provided ?? new MiniAppResources(auth, `standalone:${auth.devUserId ?? auth.initData}`),
    [provided, auth],
  )
  const disposeScheduledRef = useRef(false)
  useEffect(() => {
    if (provided) return
    disposeScheduledRef.current = false
    const owned = resources
    return () => {
      disposeScheduledRef.current = true
      queueMicrotask(() => {
        if (disposeScheduledRef.current) owned.dispose()
      })
    }
  }, [provided, resources])
  return resources
}

export function useResource<K extends ResourceKey>(args: {
  resources: MiniAppResources
  key: K
  enabled?: boolean
  active?: boolean
  strength?: ReadStrength
  ttlMs?: number
  foregroundSignal?: number
}): {
  snapshot: ResourceSnapshot<ResourceValues[K]>
  refresh: (strength?: ReadStrength) => Promise<ResourceValues[K]>
} {
  const { resources, key } = args
  const subscribe = useCallback((listener: () => void) => resources.subscribe(key, listener), [resources, key])
  const getSnapshot = useCallback(() => resources.getSnapshot(key), [resources, key])
  const snapshot = useSyncExternalStore(subscribe, getSnapshot, getSnapshot)
  const enabled = args.enabled ?? true
  const active = args.active ?? true
  const strength = args.strength ?? 'weak'
  const ttlMs = args.ttlMs ?? RESOURCE_TTL_MS[key]
  const lastActive = useRef(active)
  const lastForegroundSignal = useRef(args.foregroundSignal ?? 0)
  const lastFailedRetryAt = useRef(0)

  // Hidden keep-alive tabs stay mounted, so subscription alone is not a live
  // consumer. Only a visible screen registers here; the store uses it to decide
  // which resources a live event may re-read.
  useEffect(() => {
    if (!enabled || !active) return
    resources.setActive(key, true)
    return () => resources.setActive(key, false)
  }, [resources, key, enabled, active])

  useEffect(() => {
    const foregroundSignal = args.foregroundSignal ?? 0
    const reactivated = active && !lastActive.current
    const foregrounded = active && foregroundSignal !== lastForegroundSignal.current
    lastActive.current = active
    lastForegroundSignal.current = foregroundSignal
    if (!enabled) return
    const age = snapshot.receivedAt > 0 ? Date.now() - snapshot.receivedAt : Number.POSITIVE_INFINITY
    const strengthMissing = strength === 'strong' && snapshot.strength !== 'strong'
    // First warmup may run while hidden. Once any snapshot/error exists, stale
    // and TTL refreshes are active/foreground-only: hidden keep-alive != active
    // consumer. A failed read does not auto-loop; reactivation/foreground or an
    // explicit refresh is the retry edge.
    const needsInitial = snapshot.data === null && snapshot.error === null
    const retryEdge = snapshot.error !== null && (reactivated || foregrounded)
    const retryFailed = retryEdge && Date.now() - lastFailedRetryAt.current >= RETRY_BACKOFF_MS
    const needsActiveRefresh =
      active &&
      snapshot.data !== null &&
      snapshot.error === null &&
      (snapshot.stale || strengthMissing || age >= ttlMs)
    const needsRead = needsInitial || retryFailed || needsActiveRefresh
    const needsStrongRead =
      needsInitial ||
      retryFailed ||
      strengthMissing ||
      age >= ttlMs ||
      (snapshot.stale && !snapshot.quoteStale)
    const effectiveStrength: ReadStrength =
      strength === 'strong' && !needsStrongRead ? 'weak' : strength
    if (!needsRead || (snapshot.inflight && effectiveStrength === 'weak')) return
    if (retryFailed) lastFailedRetryAt.current = Date.now()
    // Shared owner keeps the flight alive through StrictMode's synthetic
    // cleanup/setup. A second setup joins it instead of suppressing the retry.
    void resources.ensure(key, { strength: effectiveStrength, maxAgeMs: ttlMs }).catch(() => {})
  }, [
    resources,
    key,
    enabled,
    active,
    strength,
    ttlMs,
    args.foregroundSignal,
    snapshot.data,
    snapshot.error,
    snapshot.stale,
    snapshot.quoteStale,
    snapshot.inflight,
    snapshot.receivedAt,
    snapshot.strength,
  ])

  const refresh = useCallback(
    (nextStrength: ReadStrength = strength) => resources.refresh(key, nextStrength),
    [resources, key, strength],
  )

  const selfHealRetry = useCallback(() => {
    void resources.refresh(key, strength).catch(() => {})
  }, [resources, key, strength])

  useSelfHeal({
    enabled,
    active,
    error: snapshot.error,
    inflight: snapshot.inflight,
    receivedAt: snapshot.receivedAt,
    revision: snapshot.revision,
    onRetry: selfHealRetry,
  })

  return { snapshot, refresh }
}

/** Transport health as a user-facing verdict. */
export function useTransportStale(resources: MiniAppResources, error: string | null): boolean {
  const live = useLiveSnapshot(resources)
  return error !== null || live.health === 'stale'
}

/** Raw live verdict for screens that decide on the rail's own signal. */
export function useLiveSnapshot(resources: MiniAppResources): LiveSnapshot {
  return useSyncExternalStore(
    resources.subscribeLive,
    resources.getLiveSnapshot,
    resources.getLiveSnapshot,
  )
}
