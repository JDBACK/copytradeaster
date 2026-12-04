import type { BuilderPrepareDTO } from './types'

export type WizardStep = 'wallet' | 'review' | 'signing' | 'sync'
export type RailIndex = 0 | 1 | 2 | 3

export interface WizardState {
  step: WizardStep
  address: string | null
  prepare: BuilderPrepareDTO | null
  busy: boolean
  errorCode: string | null
  errorStatus: number | null
}

export const initialWizardState: WizardState = {
  step: 'wallet',
  address: null,
  prepare: null,
  busy: false,
  errorCode: null,
  errorStatus: null,
}

export type WizardEvent =
  | { type: 'connecting' }
  | { type: 'wallet_connected'; address: string }
  | { type: 'preparing' }
  | { type: 'prepared'; prepare: BuilderPrepareDTO; address: string }
  | { type: 'preparation_failed'; code: string; status: number }
  | { type: 'signing' }
  | { type: 'signed'; signature: string }
  | { type: 'signing_failed'; code: string }
  | { type: 'submitting' }
  | { type: 'submit_failed'; code: string; status: number }
  | { type: 'restart' }
  | { type: 'dismiss_error' }

const RAIL_INDEX: Record<WizardStep, RailIndex> = { wallet: 0, review: 1, signing: 2, sync: 3 }

export function wizardReducer(state: WizardState, event: WizardEvent): WizardState {
  switch (event.type) {
    case 'connecting':
    case 'preparing':
      return { ...state, busy: true, errorCode: null, errorStatus: null }
    case 'wallet_connected':
      return { ...state, busy: false, address: event.address }
    case 'prepared':
      return { ...state, busy: false, step: 'review', address: event.address, prepare: event.prepare, errorCode: null, errorStatus: null }
    case 'preparation_failed':
      return {
        ...state,
        busy: false,
        errorCode: event.code,
        errorStatus: event.status,
        step: event.code === 'owner_conflict' || event.status === 401 ? 'wallet' : state.step,
      }
    case 'signing':
      return { ...state, busy: true, step: 'signing', errorCode: null, errorStatus: null }
    case 'signed':
      return { ...state, busy: true, step: 'sync' }
    case 'signing_failed':
      return { ...state, busy: false, step: 'review', errorCode: event.code, errorStatus: null }
    case 'submit_failed':
      return {
        ...state,
        busy: false,
        errorCode: event.code,
        errorStatus: event.status,
        step: event.code === 'approval_expired' || event.code === 'approval_unknown' ? 'wallet' : 'review',
      }
    case 'restart':
      return { ...initialWizardState }
    case 'dismiss_error':
      return { ...state, errorCode: null, errorStatus: null }
    case 'submitting':
    default:
      return state
  }
}

export const railIndex = (step: WizardStep): RailIndex => RAIL_INDEX[step]
