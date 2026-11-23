/** Session-scoped mutation lock store extracted from MiniAppResources.
 *
 * Keeps synchronous double-tap protection and cross-remount ambiguous-write
 * uncertainty completely separated from the DTO read/fencing engine. */

import type { ResourceKey } from './resources'

export type MutationKey = 'pause-resume' | 'risk' | 'notifications' | 'account-builder'

export type MutationUnknownReason =
  | 'pause'
  | 'resume'
  | 'risk'
  | 'notifications'
  | 'account-reauthorize'
  | 'account-disconnect'

export type MutationLock =
  | { state: 'active'; token: symbol }
  | { state: 'unknown'; reason: MutationUnknownReason; sinceRevision: number }

export type MutationLockState = MutationLock['state']

const MUTATION_RESOURCE_KEY: Record<MutationKey, ResourceKey> = {
  'pause-resume': 'dashboard',
  risk: 'risk',
  notifications: 'notifications',
  'account-builder': 'accountBuilder',
}

export function mutationResourceKey(key: MutationKey): ResourceKey {
  return MUTATION_RESOURCE_KEY[key]
}

export class MutationLockStore {
  private readonly locks = new Map<MutationKey, MutationLock>()

  acquire(key: MutationKey, onChange: (resourceKey: ResourceKey) => void): (() => void) | null {
    if (this.locks.has(key)) return null
    const token = Symbol(key)
    this.locks.set(key, { state: 'active', token })
    onChange(mutationResourceKey(key))
    let released = false
    return () => {
      if (released) return
      released = true
      const current = this.locks.get(key)
      if (current?.state !== 'active' || current.token !== token) return
      this.locks.delete(key)
      onChange(mutationResourceKey(key))
    }
  }

  isLocked(key: MutationKey): boolean {
    return this.locks.has(key)
  }

  state(key: MutationKey): MutationLockState | null {
    return this.locks.get(key)?.state ?? null
  }

  unknownReason(key: MutationKey): MutationUnknownReason | null {
    const current = this.locks.get(key)
    return current?.state === 'unknown' ? current.reason : null
  }

  unknownSinceRevision(key: MutationKey): number | null {
    const current = this.locks.get(key)
    return current?.state === 'unknown' ? current.sinceRevision : null
  }

  markUnknown(
    key: MutationKey,
    reason: MutationUnknownReason,
    sinceRevision: number,
    onChange: (resourceKey: ResourceKey) => void,
  ): boolean {
    const current = this.locks.get(key)
    if (current?.state !== 'active') return false
    this.locks.set(key, { state: 'unknown', reason, sinceRevision })
    onChange(mutationResourceKey(key))
    return true
  }

  resolveUnknown(key: MutationKey, onChange: (resourceKey: ResourceKey) => void): boolean {
    const current = this.locks.get(key)
    if (current?.state !== 'unknown') return false
    this.locks.delete(key)
    onChange(mutationResourceKey(key))
    return true
  }

  isResourceProtected(key: ResourceKey): boolean {
    for (const mutationKey of this.locks.keys()) {
      if (mutationResourceKey(mutationKey) === key) return true
    }
    return false
  }

  clear(): void {
    this.locks.clear()
  }
}
