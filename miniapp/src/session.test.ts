import { describe, expect, it } from 'vitest'
import { sessionDestination } from './session'
import { makeSession } from '../test/fixtures'

describe('Mini App session routing', () => {
  it.each([
    [{ connection_state: 'onboarding' as const, onboarding_state: 'APPROVAL_SENT' as const }, 'attempt_recovery'],
    [{ connection_state: 'onboarding' as const, onboarding_state: 'APPROVED' as const }, 'attempt_recovery'],
    [{ connection_state: 'onboarding' as const, onboarding_state: 'PREPARED' as const }, 'wizard'],
    [{ connection_state: 'recovery_required' as const }, 'runtime_recovery'],
  ])('routes %j -> %s', (overrides, expected) => {
    expect(sessionDestination(makeSession(overrides))).toBe(expected)
  })
})
