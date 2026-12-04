import { describe, expect, it } from 'vitest'
import {
  DISCONNECT_CONFIRM_BODY, isAccountBuilderVerified, isBuilderVerified, reasonCopy, stateCopy,
} from './accountBuilder'
import { makeAccountBuilder } from '../test/fixtures'

describe('accountBuilder view-model', () => {
  it('verifies only explicit backend verified state and never from snapshot fields alone', () => {
    expect(isBuilderVerified({ builder_verified: true })).toBe(true)
    expect(isBuilderVerified({ builder_verified: false })).toBe(false)
    expect(isBuilderVerified({})).toBe(false)

    expect(isAccountBuilderVerified(makeAccountBuilder())).toBe(true)
    for (const state of ['expiring', 'stale', 'blocked', 'unavailable', 'not_applicable'] as const) {
      expect(isAccountBuilderVerified(makeAccountBuilder({ state }))).toBe(false)
    }
    const stale = makeAccountBuilder({ state: 'stale', remediation: 'refresh' })
    expect(stale.builder_name).toBe('copytradeaster')
    expect(stale.max_fee_rate).toBe('0.0001')
    expect(isAccountBuilderVerified(stale)).toBe(false)
  })

  it.each([
    ['verified', 'success', 'Builder подтверждён'],
    ['expiring', 'warning', undefined],
    ['stale', 'warning', undefined],
    ['blocked', 'danger', undefined],
    ['unavailable', 'muted', undefined],
    ['not_applicable', 'muted', 'Прямое подключение'],
  ] as const)('stateCopy(%s)', (state, tone, exactLabel) => {
    const res = stateCopy(state)
    expect(res.tone).toBe(tone)
    if (exactLabel) expect(res.label).toBe(exactLabel)
    if (state === 'stale') expect(res.label).not.toMatch(/подтверждён/i)
  })

  it('explains every reason without leaking addresses and clarifies disconnect semantics', () => {
    const reasons = [
      'none', 'direct_account', 'account_disconnected', 'agent_invalid', 'agent_expiring',
      'builder_not_confirmed', 'builder_mismatch', 'fee_mismatch', 'transient_unavailable',
      'snapshot_missing', 'identity_changed',
    ] as const
    for (const reason of reasons) {
      const copy = reasonCopy(reason)
      expect(copy.length).toBeGreaterThan(0)
      expect(copy).not.toMatch(/0x[0-9a-fA-F]{4,}/)
    }
    expect(DISCONNECT_CONFIRM_BODY).toContain('не отзывается')
  })
})
