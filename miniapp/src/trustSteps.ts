export const TRUST_STEP = {
  wallet: 'Кошелёк',
  agent: 'Agent',
  builder: 'Builder',
  sync: 'Сверка',
} as const

export type TrustStepKey = keyof typeof TRUST_STEP

export const TRUST_RAIL_STEPS: readonly TrustStepKey[] = ['wallet', 'agent', 'builder', 'sync']
