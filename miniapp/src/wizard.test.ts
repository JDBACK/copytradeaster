import { describe, expect, it } from 'vitest'
import { initialWizardState, railIndex, wizardReducer } from './wizard'
import { makePrepare } from '../test/fixtures'

const prepare = makePrepare()
const prepared = () => wizardReducer(initialWizardState, { type: 'prepared', prepare, address: '0xabc' })

describe('wizard reducer', () => {
  it('walks wallet -> review on a successful prepare', () => {
    let s = wizardReducer(initialWizardState, { type: 'connecting' })
    expect(s.busy).toBe(true)
    s = wizardReducer(s, { type: 'wallet_connected', address: '0xabc' })
    expect(s.address).toBe('0xabc')
    s = wizardReducer(wizardReducer(s, { type: 'preparing' }), { type: 'prepared', prepare, address: '0xabc' })
    expect(s).toMatchObject({ step: 'review', busy: false, prepare: { pending_id: 'pid' } })
  })

  it('returns to wallet on owner_conflict and keeps review on wallet_rejected', () => {
    const conflict = wizardReducer(prepared(), { type: 'preparation_failed', code: 'owner_conflict', status: 400 })
    expect(conflict).toMatchObject({ step: 'wallet', errorCode: 'owner_conflict' })

    let s = wizardReducer(prepared(), { type: 'signing' })
    expect(s.step).toBe('signing')
    s = wizardReducer(s, { type: 'signing_failed', code: 'wallet_rejected' })
    expect(s).toMatchObject({ step: 'review', errorCode: 'wallet_rejected', busy: false })
  })

  it('moves to sync after signing and handles approval_expired vs other submit failures', () => {
    const synced = wizardReducer(prepared(), { type: 'signed', signature: '0xsig' })
    expect(synced).toMatchObject({ step: 'sync', busy: true })

    const expired = wizardReducer(synced, { type: 'submit_failed', code: 'approval_expired', status: 400 })
    expect(expired.step).toBe('wallet')
    expect(wizardReducer(expired, { type: 'restart' })).toEqual(initialWizardState)

    expect(wizardReducer(synced, { type: 'submit_failed', code: 'agent_not_confirmed', status: 400 }).step).toBe('review')
  })

  it('maps rail positions for the trust rail', () => {
    expect(['wallet', 'review', 'signing', 'sync'].map((step) => railIndex(step as never))).toEqual([0, 1, 2, 3])
  })
})
