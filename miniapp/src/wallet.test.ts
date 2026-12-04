import { afterEach, describe, expect, it, vi } from 'vitest'
import {
  createInjectedAdapter, maskEvmAddress, REGISTRATION_CHAIN_HEX, resolveWalletAdapter,
  validateApproveAgentTypedData, WalletError, walletConnectProjectId,
  type ApproveAgentPrepareShape, type WalletAdapter,
} from './wallet'
import { TEST_AGENT, TEST_BUILDER, TEST_USER } from '../test/fixtures'

const installProvider = (request: ReturnType<typeof vi.fn>) => {
  vi.stubGlobal('window', { ethereum: { request } })
  return request
}

const prepareDto = (overrides: Partial<ApproveAgentPrepareShape> = {}): ApproveAgentPrepareShape => ({
  user_masked: maskEvmAddress(TEST_USER),
  agent_masked: maskEvmAddress(TEST_AGENT),
  builder_masked: maskEvmAddress(TEST_BUILDER),
  builder_name: 'copytradeaster',
  max_fee_rate: '0.0001',
  ...overrides,
})

const typedData = (
  domain: Record<string, unknown> = {},
  message: Record<string, unknown> = {},
  top: Record<string, unknown> = {},
): Record<string, unknown> => ({
  primaryType: 'ApproveAgent',
  domain: {
    name: 'AsterSignTransaction', version: '1', chainId: 56,
    verifyingContract: '0x0000000000000000000000000000000000000000', ...domain,
  },
  message: {
    AgentName: 'copytradeaster', AgentAddress: TEST_AGENT, Expired: 1_800_000_000_000,
    CanSpotTrade: false, CanPerpTrade: true, CanWithdraw: false,
    Builder: TEST_BUILDER, MaxFeeRate: '0.0001', BuilderName: 'copytradeaster',
    AsterChain: 'Testnet', User: TEST_USER, Nonce: 123456789, ...message,
  },
  ...top,
})

afterEach(() => vi.unstubAllGlobals())

describe('injected wallet adapter', () => {
  it('connects, signs, switches/adds BSC chain 56, and handles missing provider', async () => {
    vi.stubGlobal('window', {})
    expect(createInjectedAdapter()).toBeNull()
    expect(walletConnectProjectId()).toBe('')
    await expect(resolveWalletAdapter({ current: null })).rejects.toMatchObject({ code: 'no_wallet' })

    const req = installProvider(vi.fn(async ({ method }: { method: string }) => {
      if (method === 'eth_requestAccounts') return [TEST_USER, '0xdef']
      if (method === 'eth_signTypedData_v4') return '0xsig'
      return null
    }))
    const ref = { current: null as WalletAdapter | null }
    const adapter = await resolveWalletAdapter(ref)
    expect(await resolveWalletAdapter(ref)).toBe(adapter)
    expect(adapter.kind).toBe('injected')
    await expect(adapter.connect()).resolves.toBe(TEST_USER)
    const typed = { primaryType: 'ApproveAgent', message: { User: '0xabc' } }
    await expect(adapter.signTypedData('0xabc', typed)).resolves.toBe('0xsig')
    expect(req).toHaveBeenCalledWith({ method: 'eth_signTypedData_v4', params: ['0xabc', JSON.stringify(typed)] })

    await adapter.switchToRegistrationChain()
    expect(req).toHaveBeenCalledWith({ method: 'wallet_switchEthereumChain', params: [{ chainId: REGISTRATION_CHAIN_HEX }] })
  })

  it('adds BSC chain on 4902 and maps 4001/RPC/empty accounts to WalletError codes', async () => {
    const addReq = installProvider(
      vi.fn().mockRejectedValueOnce(Object.assign(new Error('unknown'), { code: 4902 })).mockResolvedValueOnce(null),
    )
    await createInjectedAdapter()!.switchToRegistrationChain()
    expect(addReq).toHaveBeenLastCalledWith({
      method: 'wallet_addEthereumChain',
      params: [expect.objectContaining({ chainId: REGISTRATION_CHAIN_HEX })],
    })

    installProvider(vi.fn().mockRejectedValue(Object.assign(new Error('rejected'), { code: 4001 })))
    await expect(createInjectedAdapter()!.connect()).rejects.toMatchObject({ code: 'wallet_rejected' })
    await expect(createInjectedAdapter()!.signTypedData('0xabc', {})).rejects.toBeInstanceOf(WalletError)

    installProvider(vi.fn().mockRejectedValue(Object.assign(new Error('rpc'), { code: -32603 })))
    await expect(createInjectedAdapter()!.signTypedData('0xabc', {})).rejects.toMatchObject({ code: 'wallet_unavailable' })

    installProvider(vi.fn(async () => []))
    await expect(createInjectedAdapter()!.connect()).rejects.toMatchObject({ code: 'no_wallet' })
  })
})

describe('validateApproveAgentTypedData (SEC-09 WYSIWYS)', () => {
  it('accepts valid testnet and mainnet ApproveAgent payloads matching the DTO', () => {
    expect(() => validateApproveAgentTypedData(
      typedData(), TEST_USER.toUpperCase().replace('0X', '0x'), prepareDto(), 'testnet',
    )).not.toThrow()
    expect(() => validateApproveAgentTypedData(
      typedData({}, { AsterChain: 'Mainnet', MaxFeeRate: '0.001' }),
      TEST_USER, prepareDto({ max_fee_rate: '0.0010' }), 'mainnet',
    )).not.toThrow()
  })

  it.each([
    ['wrong primaryType', typedData({}, {}, { primaryType: 'WithdrawAll' }), prepareDto(), 'testnet', 'invalid_signature_payload'],
    ['wrong domain name', typedData({ name: 'EvilDomain' }), prepareDto(), 'testnet', 'invalid_signature_payload'],
    ['wrong chainId', typedData({ chainId: 1 }), prepareDto(), 'testnet', 'invalid_signature_payload'],
    ['CanWithdraw enabled', typedData({}, { CanWithdraw: true }), prepareDto(), 'testnet', 'invalid_signature_payload'],
    ['CanSpotTrade enabled', typedData({}, { CanSpotTrade: true }), prepareDto(), 'testnet', 'invalid_signature_payload'],
    ['CanPerpTrade disabled', typedData({}, { CanPerpTrade: false }), prepareDto(), 'testnet', 'invalid_signature_payload'],
    ['mismatched User', typedData({}, { User: '0x9999999999999999999999999999999999999999' }), prepareDto(), 'testnet', 'wallet_account_mismatch'],
    ['MaxFeeRate zero', typedData({}, { MaxFeeRate: '0' }), prepareDto({ max_fee_rate: '0' }), 'testnet', 'invalid_signature_payload'],
    ['MaxFeeRate negative', typedData({}, { MaxFeeRate: '-0.0001' }), prepareDto({ max_fee_rate: '-0.0001' }), 'testnet', 'invalid_signature_payload'],
    ['MaxFeeRate > 0.001', typedData({}, { MaxFeeRate: '0.0011' }), prepareDto({ max_fee_rate: '0.0011' }), 'testnet', 'invalid_signature_payload'],
    ['MaxFeeRate differs from DTO', typedData({}, { MaxFeeRate: '0.0005' }), prepareDto({ max_fee_rate: '0.0001' }), 'testnet', 'invalid_signature_payload'],
    ['Builder tampered', typedData({}, { Builder: '0xdeadbeefdeadbeefdeadbeefdeadbeefdeadbeef' }), prepareDto(), 'testnet', 'invalid_signature_payload'],
    ['AgentAddress tampered', typedData({}, { AgentAddress: '0xdeadbeefdeadbeefdeadbeefdeadbeefdeadbeef' }), prepareDto(), 'testnet', 'invalid_signature_payload'],
    ['BuilderName tampered', typedData({}, { BuilderName: 'evil-builder' }), prepareDto(), 'testnet', 'invalid_signature_payload'],
    ['Mainnet on testnet', typedData({}, { AsterChain: 'Mainnet' }), prepareDto(), 'testnet', 'invalid_signature_payload'],
    ['Testnet on mainnet', typedData({}, { AsterChain: 'Testnet' }), prepareDto(), 'mainnet', 'invalid_signature_payload'],
    ['AsterChain unknown', typedData({}, { AsterChain: 'Devnet' }), prepareDto(), 'testnet', 'invalid_signature_payload'],
    ['missing message', { primaryType: 'ApproveAgent', domain: { name: 'AsterSignTransaction', chainId: 56 } }, prepareDto(), 'testnet', 'invalid_signature_payload'],
  ])('rejects tampered payload: %s', (_label, payload, dto, env, code) => {
    expect(() => validateApproveAgentTypedData(payload, TEST_USER, dto, env)).toThrowError(
      expect.objectContaining({ code }),
    )
  })
})
