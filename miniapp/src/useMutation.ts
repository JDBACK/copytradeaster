import { useEffect } from 'react'
import { errorCodeOf } from './api'
import type {
  MiniAppResources, MutationKey, MutationUnknownReason,
  ResourceKey, ResourceSnapshot, ResourceValues,
} from './resources'

export function useUnknownMutationResolver<K extends ResourceKey>({
  resources, mutationKey, snapshot, onlyReason, onResolved,
}: {
  resources: MiniAppResources; mutationKey: MutationKey
  snapshot: ResourceSnapshot<ResourceValues[K]>; onlyReason?: MutationUnknownReason; onResolved?: () => void
}): void {
  const state = resources.mutationState(mutationKey)
  const reason = resources.mutationUnknownReason(mutationKey)
  const sinceRevision = resources.mutationUnknownSinceRevision(mutationKey)

  useEffect(() => {
    if (state !== 'unknown' || sinceRevision === null) return
    if (onlyReason !== undefined && reason !== onlyReason) return
    if (snapshot.revision > sinceRevision && snapshot.data !== null && snapshot.error === null && !snapshot.stale && snapshot.strength === 'strong') {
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

export async function runAmbiguousMutation<K extends ResourceKey>({
  resources, mutationKey, resourceKey, unknownReason, mutate, isVerified,
  publishVerified = false, invalidateOnSuccess = [],
}: {
  resources: MiniAppResources; mutationKey: MutationKey; resourceKey: K
  unknownReason: MutationUnknownReason; mutate: () => Promise<ResourceValues[K]>
  isVerified: (current: ResourceValues[K]) => boolean
  publishVerified?: boolean; invalidateOnSuccess?: readonly ResourceKey[]
}): Promise<AmbiguousMutationOutcome<ResourceValues[K]>> {
  const release = resources.acquireMutation(mutationKey)
  if (!release) return { status: 'locked' }
  try {
    const next = await mutate()
    resources.publishConfirmed(resourceKey, next)
    if (invalidateOnSuccess.length) resources.invalidate(invalidateOnSuccess)
    return { status: 'confirmed', data: next }
  } catch (err) {
    if (resources.handleInvalidSessionError(err)) return { status: 'auth_lost' }
    const code = errorCodeOf(err)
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
        if (resources.handleInvalidSessionError(verifyErr)) return { status: 'auth_lost' }
        resources.markMutationUnknown(mutationKey, unknownReason)
        return { status: 'failed', code, unknown: true }
      }
    }
    return { status: 'failed', code, unknown: false }
  } finally {
    release()
  }
}
