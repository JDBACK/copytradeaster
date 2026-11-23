/** Shared mutation reconciliation helpers (P0-FE-LOCK).
 *
 * Unifies the ambiguous network/timeout verification flow and the unknown-
 * mutation auto-resolver across Home, Risk, Notifications and AccountBuilder so
 * `handleInvalidSessionError` and `strength: 'strong'` while unknown are
 * enforced structurally rather than copy-pasted. */

import { useEffect } from 'react'
import { ApiError } from './api'
import type {
  MiniAppResources,
  MutationKey,
  MutationUnknownReason,
  ReadStrength,
  ResourceKey,
  ResourceSnapshot,
  ResourceValues,
} from './resources'

/** Derive read strength structurally so an unknown-mutation lock can never
 * deadlock waiting for a strong read on a healthy live WebSocket. */
export function strengthForMutation(
  defaultStrength: ReadStrength,
  mutationUnknown: boolean,
): ReadStrength {
  return mutationUnknown ? 'strong' : defaultStrength
}

/** Auto-resolve a retained unknown mutation lock once a post-boundary strong
 * resource snapshot lands without error or staleness. */
export function useUnknownMutationResolver<K extends ResourceKey>(args: {
  resources: MiniAppResources
  mutationKey: MutationKey
  snapshot: ResourceSnapshot<ResourceValues[K]>
  /** Optional filter when one mutation key tracks multiple reasons (e.g. account-reauthorize vs account-disconnect). */
  onlyReason?: MutationUnknownReason
  onResolved?: () => void
}): void {
  const { resources, mutationKey, snapshot, onlyReason, onResolved } = args
  const state = resources.mutationState(mutationKey)
  const reason = resources.mutationUnknownReason(mutationKey)
  const sinceRevision = resources.mutationUnknownSinceRevision(mutationKey)

  useEffect(() => {
    if (state !== 'unknown' || sinceRevision === null) return
    if (onlyReason !== undefined && reason !== onlyReason) return
    if (
      snapshot.revision > sinceRevision &&
      snapshot.data !== null &&
      snapshot.error === null &&
      !snapshot.stale &&
      snapshot.strength === 'strong'
    ) {
      resources.resolveUnknownMutation(mutationKey)
      onResolved?.()
    }
  }, [mutationKey, onResolved, onlyReason, reason, resources, sinceRevision, snapshot, state])
}

export type AmbiguousMutationOutcome<T> =
  | { status: 'confirmed'; data: T }
  | { status: 'verified'; data: T }
  | { status: 'auth_lost' }
  | { status: 'locked' }
  | { status: 'failed'; code: string; unknown: boolean }

/** Execute a resource-backed mutation under the session-owned mutation lock with
 * fenced strong reconciliation on ambiguous network/timeout failures. */
export async function runAmbiguousMutation<K extends ResourceKey>(args: {
  resources: MiniAppResources
  mutationKey: MutationKey
  resourceKey: K
  unknownReason: MutationUnknownReason
  mutate: () => Promise<ResourceValues[K]>
  isVerified: (current: ResourceValues[K]) => boolean
  publishVerified?: boolean
  invalidateOnSuccess?: readonly ResourceKey[]
}): Promise<AmbiguousMutationOutcome<ResourceValues[K]>> {
  const {
    resources,
    mutationKey,
    resourceKey,
    unknownReason,
    mutate,
    isVerified,
    publishVerified = false,
    invalidateOnSuccess = [],
  } = args
  const release = resources.acquireMutation(mutationKey)
  if (!release) return { status: 'locked' }

  try {
    const next = await mutate()
    resources.publishConfirmed(resourceKey, next)
    if (invalidateOnSuccess.length) resources.invalidate(invalidateOnSuccess)
    return { status: 'confirmed', data: next }
  } catch (err) {
    if (resources.handleInvalidSessionError(err)) {
      return { status: 'auth_lost' }
    }
    const code = err instanceof ApiError ? err.code : 'network_error'
    if (code === 'network_error' || code === 'timeout_error') {
      try {
        resources.invalidate([resourceKey])
        const current = await resources.refreshCurrent(resourceKey, 'strong')
        if (isVerified(current)) {
          if (publishVerified) resources.publishConfirmed(resourceKey, current)
          if (invalidateOnSuccess.length) resources.invalidate(invalidateOnSuccess)
          return { status: 'verified', data: current }
        }
      } catch (verifyErr) {
        if (resources.handleInvalidSessionError(verifyErr)) {
          return { status: 'auth_lost' }
        }
        resources.markMutationUnknown(mutationKey, unknownReason)
        return { status: 'failed', code, unknown: true }
      }
    }
    return { status: 'failed', code, unknown: false }
  } finally {
    release()
  }
}
