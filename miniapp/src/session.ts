import type { MiniAppSessionDTO } from './types'

export type SessionDestination =
  | 'runtime_recovery'
  | 'attempt_recovery'
  | 'home'
  | 'wizard'
  | 'pending'
  | 'rejected'
  | 'invalid'

export function sessionDestination(session: MiniAppSessionDTO): SessionDestination {
  if (session.access_state === 'pending' || session.access_state === 'rejected') return session.access_state
  if (session.access_state !== 'approved') return 'invalid'
  if (session.connection_state === 'recovery_required') return 'runtime_recovery'
  if (session.account_connected || session.connection_state === 'connected') return 'home'
  if (
    session.connection_state === 'onboarding' &&
    (session.onboarding_state === 'APPROVAL_SENT' || session.onboarding_state === 'APPROVED')
  ) {
    return 'attempt_recovery'
  }
  return 'wizard'
}
