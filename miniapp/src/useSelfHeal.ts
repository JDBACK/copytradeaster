import { useEffect, useRef } from 'react'

export const SELF_HEAL_BACKOFF_MS = [1_000, 2_000, 5_000, 10_000, 20_000] as const

export function useSelfHeal({
  enabled,
  active,
  error,
  inflight,
  receivedAt,
  errorRevision,
  onRetry,
}: {
  enabled: boolean
  active: boolean
  error: string | null
  inflight: boolean
  receivedAt: number
  errorRevision?: number
  onRetry: () => void
}): void {
  const failures = useRef(0)
  const settledAt = useRef(receivedAt)
  const retryRef = useRef(onRetry)

  useEffect(() => {
    retryRef.current = onRetry
  }, [onRetry])

  useEffect(() => {
    if (receivedAt > 0 && receivedAt !== settledAt.current) {
      settledAt.current = receivedAt
      failures.current = 0
    }
    if (!enabled || !active || error === null || inflight) return
    const delay = SELF_HEAL_BACKOFF_MS[Math.min(failures.current, SELF_HEAL_BACKOFF_MS.length - 1)]
    const timer = setTimeout(() => {
      failures.current += 1
      retryRef.current()
    }, delay)
    return () => clearTimeout(timer)
  }, [enabled, active, error, inflight, receivedAt, errorRevision])
}
