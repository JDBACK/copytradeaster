/** Pure Notifications view helpers (эталон 06-settings, P2.3).
 *
 * Mutation locking and ambiguity resolution now live in MutationLockStore
 * (mutationLocks.ts) shared across every screen. */

/** Safe delivery lines: counts as-is, timestamps rendered by formatTime. */
export function failedCountTone(failed: number): 'muted' | 'danger' {
  return failed > 0 ? 'danger' : 'muted'
}
