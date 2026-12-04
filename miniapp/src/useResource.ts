import { useCallback, useEffect, useMemo, useRef, useSyncExternalStore } from 'react'
import type { AuthContext } from './api'
import { railSpeaks, type LiveSnapshot } from './live'
import {
  MiniAppResources, RESOURCE_TTL_MS,
  type ReadStrength, type ResourceKey, type ResourceSnapshot, type ResourceValues,
} from './resources'
import { useSelfHeal } from './useSelfHeal'

const RETRY_BACKOFF_MS = 1_000

export function useScreenResources(provided: MiniAppResources | undefined, auth: AuthContext): MiniAppResources {
  const resources = useMemo(
    () => provided ?? new MiniAppResources(auth, `standalone:${auth.devUserId ?? auth.initData}`),
    [provided, auth],
  )
  const disposeScheduled = useRef(false)
  useEffect(() => {
    if (provided) return
    disposeScheduled.current = false
    const owned = resources
    return () => {
      disposeScheduled.current = true
      // Defer disposal one microtask so React 19 StrictMode remounts cancel it.
      queueMicrotask(() => { if (disposeScheduled.current) owned.dispose() })
    }
  }, [provided, resources])
  return resources
}

type ResourceHookArgs<K extends ResourceKey> = {
  resources: MiniAppResources; key: K; enabled?: boolean; active?: boolean
  strength?: ReadStrength; ttlMs?: number; foregroundSignal?: number
}

export function useResource<K extends ResourceKey>(args: ResourceHookArgs<K>): {
  snapshot: ResourceSnapshot<ResourceValues[K]>
  refresh: (strength?: ReadStrength) => Promise<ResourceValues[K]>
} {
  const { resources, key } = args
  const subscribe = useCallback((l: () => void) => resources.subscribe(key, l), [resources, key])
  const getSnapshot = useCallback(() => resources.getSnapshot(key), [resources, key])
  const snapshot = useSyncExternalStore(subscribe, getSnapshot, getSnapshot)
  const enabled = args.enabled ?? true
  const active = args.active ?? true
  const strength = args.strength ?? 'weak'
  const ttlMs = args.ttlMs ?? RESOURCE_TTL_MS[key]
  const lastActive = useRef(active)
  const lastFg = useRef(args.foregroundSignal ?? 0)
  const lastFailedRetryAt = useRef(0)

  useEffect(() => {
    if (!enabled || !active) return
    resources.setActive(key, true)
    return () => resources.setActive(key, false)
  }, [resources, key, enabled, active])

  useEffect(() => {
    const fg = args.foregroundSignal ?? 0
    const reactivated = active && !lastActive.current
    const foregrounded = active && fg !== lastFg.current
    lastActive.current = active
    lastFg.current = fg
    if (!enabled) return
    const age = snapshot.receivedAt > 0 ? Date.now() - snapshot.receivedAt : Number.POSITIVE_INFINITY
    const strengthMissing = strength === 'strong' && snapshot.strength !== 'strong'
    const needsInitial = snapshot.data === null && snapshot.error === null
    const retryFailed = snapshot.error !== null && (reactivated || foregrounded) && Date.now() - lastFailedRetryAt.current >= RETRY_BACKOFF_MS
    const needsActive = active && snapshot.data !== null && snapshot.error === null && (snapshot.stale || strengthMissing || age >= ttlMs)
    const needsStrong = needsInitial || retryFailed || strengthMissing || age >= ttlMs || (snapshot.stale && !snapshot.quoteStale)
    const effective: ReadStrength = strength === 'strong' && !needsStrong ? 'weak' : strength
    if (!(needsInitial || retryFailed || needsActive) || (snapshot.inflight && effective === 'weak')) return
    if (retryFailed) lastFailedRetryAt.current = Date.now()
    void resources.ensure(key, { strength: effective, maxAgeMs: ttlMs }).catch(() => {})
  }, [
    resources, key, enabled, active, strength, ttlMs, args.foregroundSignal,
    snapshot.data, snapshot.error, snapshot.stale, snapshot.quoteStale,
    snapshot.inflight, snapshot.receivedAt, snapshot.strength,
  ])

  const refresh = useCallback((s: ReadStrength = strength) => resources.refresh(key, s), [resources, key, strength])
  const selfHealRetry = useCallback(() => { void resources.refresh(key, strength).catch(() => {}) }, [resources, key, strength])

  useSelfHeal({
    enabled, active, error: snapshot.error, inflight: snapshot.inflight,
    receivedAt: snapshot.receivedAt, errorRevision: snapshot.errorRevision, onRetry: selfHealRetry,
  })
  return { snapshot, refresh }
}

export function useResourceScreen<K extends ResourceKey>(args: ResourceHookArgs<K> & { forceStrong?: boolean }): {
  snapshot: ResourceSnapshot<ResourceValues[K]>
  refresh: (strength?: ReadStrength) => Promise<ResourceValues[K]>
  live: LiveSnapshot; transportUnhealthy: boolean; transportStale: boolean; railOwnsOutage: boolean
} {
  const live = useLiveSnapshot(args.resources)
  const strength: ReadStrength = args.forceStrong ? 'strong' : (args.strength ?? (live.health === 'live' ? 'weak' : 'strong'))
  const { snapshot, refresh } = useResource({ ...args, strength })
  const hasData = snapshot.data !== null
  const transportUnhealthy = snapshot.error !== null || live.health === 'stale'
  return {
    snapshot, refresh, live, transportUnhealthy,
    transportStale: hasData && transportUnhealthy,
    railOwnsOutage: railSpeaks(live, hasData),
  }
}

export function useLiveSnapshot(resources: MiniAppResources): LiveSnapshot {
  return useSyncExternalStore(resources.subscribeLive, resources.getLiveSnapshot, resources.getLiveSnapshot)
}
