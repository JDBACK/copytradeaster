/** Shared bounded self-healing backoff hook for resource and history reads.
 *
 * A failed read retries by itself while the screen is visible, widening its
 * delay across consecutive failures. Only a real landed response
 * (`receivedAt > 0 && receivedAt !== settledAt`) resets the backoff ladder;
 * clearing `error` on retry start or resetting `receivedAt` to `0` on
 * invalidation must never pin retries at 1 s. */

import { useEffect, useRef } from 'react'

export const SELF_HEAL_BACKOFF_MS = [1_000, 2_000, 5_000, 10_000, 20_000] as const

export function useSelfHeal(args: {
  enabled: boolean
  active: boolean
  error: string | null
  inflight: boolean
  receivedAt: number
  revision?: number
  onRetry: () => void
}): void {
  const { enabled, active, error, inflight, receivedAt, revision, onRetry } = args
  const failures = useRef(0)
  const settledAt = useRef(receivedAt)
  const retryRef = useRef(onRetry)

  useEffect(() => {
    retryRef.current = onRetry
  }, [onRetry])

  useEffect(() => {
    if (!enabled || !active) return
    if (receivedAt > 0 && receivedAt !== settledAt.current) {
      settledAt.current = receivedAt
      failures.current = 0
      return
    }
    if (error === null || inflight) return
    const delay = SELF_HEAL_BACKOFF_MS[Math.min(failures.current, SELF_HEAL_BACKOFF_MS.length - 1)]
    const timer = setTimeout(() => {
      failures.current += 1
      retryRef.current()
    }, delay)
    return () => clearTimeout(timer)
  }, [enabled, active, error, inflight, receivedAt, revision])
}
