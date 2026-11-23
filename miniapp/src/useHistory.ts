import { useCallback, useEffect, useMemo, useSyncExternalStore } from 'react'
import { historyKey, type HistoryQuery, type HistoryResources } from './historyResources'
import { useSelfHeal } from './useSelfHeal'

export function useHistory<Q extends HistoryQuery>(
  resources: HistoryResources,
  input: Q,
  active = true,
  foregroundSignal = 0,
) {
  const key = historyKey(input)
  // Query identity changes only with canonical values, never with property order or object identity.
  const query = useMemo(() => JSON.parse(key) as Q, [key])
  const subscribe = useCallback((listener: () => void) => resources.subscribe(query, listener), [resources, query])
  const get = useCallback(() => resources.get(query), [resources, query])
  const snapshot = useSyncExternalStore(subscribe, get, get)

  useEffect(() => {
    if (active) void resources.load(query)
  }, [resources, query, active, foregroundSignal])

  // Hidden keep-alive tabs stay mounted: a live invalidation must not re-read
  // their history, because activation already revalidates them.
  useEffect(() => {
    if (!active) return
    resources.setActive(query, true)
    return () => resources.setActive(query, false)
  }, [resources, query, active])

  const selfHealRetry = useCallback(() => {
    void resources.retry(query).catch(() => {})
  }, [resources, query])

  useSelfHeal({
    enabled: true,
    active,
    error: snapshot.error,
    inflight: snapshot.loading,
    receivedAt: snapshot.receivedAt,
    onRetry: selfHealRetry,
  })

  const retry = useCallback(() => resources.retry(query), [resources, query])
  const refresh = useCallback(() => resources.load(query, 'refresh'), [resources, query])
  const more = useCallback(() => resources.load(query, 'more'), [resources, query])
  const fills = useCallback(() => resources.load(query, 'fills'), [resources, query])
  const events = useCallback(() => resources.load(query, 'events'), [resources, query])

  return useMemo(
    () => ({ ...snapshot, retry, refresh, more, fills, events }),
    [snapshot, retry, refresh, more, fills, events],
  )
}
