import { describe, expect, it } from 'vitest'
import { describeError } from './errors'

describe('describeError', () => {
  it('distinguishes global gates, not_ready, live_unavailable, and generic outages', () => {
    expect(describeError('global_emergency_active')).toMatchObject({
      title: expect.stringMatching(/глобальная защита/i),
      hint: expect.stringMatching(/оператор/i),
    })
    expect(describeError('global_pause_active')).toMatchObject({
      title: expect.stringMatching(/приостановлены/i),
      hint: expect.stringMatching(/оператор/i),
    })
    expect(describeError('service_unavailable').title).toBe('Сервис недоступен')

    const notReady = describeError('not_ready')
    expect(notReady.title).toMatch(/запуск/i)
    expect(notReady.hint).toMatch(/секунд/i)
    expect(notReady.hint).not.toMatch(/заново/i)

    const liveOff = describeError('live_unavailable')
    expect(liveOff.title).toMatch(/недоступны/i)
    expect(liveOff.hint).toMatch(/обновляются сами/i)
    expect(liveOff.hint).not.toMatch(/заново/i)
  })

  it('maps every runtime Builder, Agent, Config, Transport and Wallet WYSIWYS code to dedicated copy', () => {
    const fallback = describeError('__nonexistent_code__')
    const requiredCodes = [
      'builder_not_confirmed', 'builder_mismatch', 'builder_fee_mismatch', 'identity_changed',
      'reauthorize_unavailable', 'invalid_config', 'agent_not_found', 'agent_invalid',
      'agent_signer_mismatch', 'agent_read_permission', 'agent_perp_permission',
      'agent_withdraw_permission', 'agent_expired', 'agent_ip_whitelist', 'timeout_error',
      'invalid_response', 'unclassified_error', 'wallet_account_mismatch',
      'invalid_signature_payload', 'forbidden',
    ]
    for (const code of requiredCodes) {
      const copy = describeError(code)
      expect(copy.title).not.toBe(fallback.title)
      expect(copy.hint.length).toBeGreaterThan(10)
    }
  })
})
