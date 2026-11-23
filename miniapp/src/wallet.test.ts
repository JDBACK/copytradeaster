import { afterEach, describe, expect, it, vi } from 'vitest'
import {
  createInjectedAdapter,
  maskEvmAddress,
  REGISTRATION_CHAIN_HEX,
  resolveWalletAdapter,
  validateApproveAgentTypedData,
  WalletError,
  walletConnectProjectId,
  type ApproveAgentPrepareShape,
  type WalletAdapter,
} from './wallet'

interface ProviderMock {
  ethereum: {
    request: ReturnType<typeof vi.fn>
  }
}

function installProvider(request: ReturnType<typeof vi.fn>): ProviderMock {
  const mock = { ethereum: { request } }
  vi.stubGlobal('window', mock)
  return mock
}

const USER = '0x111111111111111111111111111111111111abcd'
const AGENT = '0x222222222222222222222222222222222222ef01'
const BUILDER = '0x2576e9E40A9280721CC15c57BA2F2E1C1c536EF8'

function validPrepareDto(overrides: Partial<ApproveAgentPrepareShape> = {}): ApproveAgentPrepareShape {
  return {
    user_masked: maskEvmAddress(USER),
    agent_masked: maskEvmAddress(AGENT),
    builder_masked: maskEvmAddress(BUILDER),
    builder_name: 'copytradeaster',
    max_fee_rate: '0.0001',
    ...overrides,
  }
}

function validTypedData(
  domainOverrides: Record<string, unknown> = {},
  messageOverrides: Record<string, unknown> = {},
  topOverrides: Record<string, unknown> = {},
): Record<string, unknown> {
  return {
    primaryType: 'ApproveAgent',
    domain: {
      name: 'AsterSignTransaction',
      version: '1',
      chainId: 56,
      verifyingContract: '0x0000000000000000000000000000000000000000',
      ...domainOverrides,
    },
    message: {
      AgentName: 'copytradeaster',
      AgentAddress: AGENT,
      Expired: 1_800_000_000_000,
      CanSpotTrade: false,
      CanPerpTrade: true,
      CanWithdraw: false,
      Builder: BUILDER,
      MaxFeeRate: '0.0001',
      BuilderName: 'copytradeaster',
      AsterChain: 'Testnet',
      User: USER,
      Nonce: 123456789,
      ...messageOverrides,
    },
    ...topOverrides,
  }
}

afterEach(() => {
  vi.unstubAllGlobals()
})

describe('injected wallet adapter', () => {
  it('returns null without window.ethereum', () => {
    vi.stubGlobal('window', {})
    expect(createInjectedAdapter()).toBeNull()
  })

  it('connects and returns the first account', async () => {
    const request = vi.fn(async () => ['0xabc', '0xdef'])
    installProvider(request)
    const adapter = createInjectedAdapter()
    expect(adapter).not.toBeNull()
    await expect(adapter!.connect()).resolves.toBe('0xabc')
    expect(request).toHaveBeenCalledWith({ method: 'eth_requestAccounts' })
  })

  it('signs typed data with the JSON-stringified payload', async () => {
    const request = vi.fn(async () => '0xsig')
    installProvider(request)
    const adapter = createInjectedAdapter()!
    const typed = { primaryType: 'ApproveAgent', message: { User: '0xabc' } }
    await expect(adapter.signTypedData('0xabc', typed)).resolves.toBe('0xsig')
    expect(request).toHaveBeenCalledWith({
      method: 'eth_signTypedData_v4',
      params: ['0xabc', JSON.stringify(typed)],
    })
  })

  it('switches to the registration chain 56 (0x38)', async () => {
    const request = vi.fn(async () => null)
    installProvider(request)
    const adapter = createInjectedAdapter()!
    await adapter.switchToRegistrationChain()
    expect(request).toHaveBeenCalledWith({
      method: 'wallet_switchEthereumChain',
      params: [{ chainId: REGISTRATION_CHAIN_HEX }],
    })
  })

  it('adds the BSC chain when the wallet does not know it (4902)', async () => {
    const request = vi
      .fn()
      .mockRejectedValueOnce(Object.assign(new Error('unrecognized chain'), { code: 4902 }))
      .mockResolvedValueOnce(null)
    installProvider(request)
    const adapter = createInjectedAdapter()!
    await adapter.switchToRegistrationChain()
    expect(request).toHaveBeenLastCalledWith({
      method: 'wallet_addEthereumChain',
      params: [expect.objectContaining({ chainId: REGISTRATION_CHAIN_HEX })],
    })
  })

  it('maps user rejection (4001) to wallet_rejected and generic RPC -32603 to wallet_unavailable', async () => {
    const reject4001 = vi
      .fn()
      .mockRejectedValue(Object.assign(new Error('user rejected'), { code: 4001 }))
    installProvider(reject4001)
    const adapter = createInjectedAdapter()!
    await expect(adapter.connect()).rejects.toMatchObject({ code: 'wallet_rejected' })
    await expect(adapter.signTypedData('0xabc', {})).rejects.toBeInstanceOf(WalletError)

    const rpc32603 = vi
      .fn()
      .mockRejectedValue(Object.assign(new Error('internal rpc error'), { code: -32603 }))
    installProvider(rpc32603)
    const adapter2 = createInjectedAdapter()!
    await expect(adapter2.signTypedData('0xabc', {})).rejects.toMatchObject({
      code: 'wallet_unavailable',
    })
  })

  it('throws no_wallet when the wallet returns an empty account list', async () => {
    installProvider(vi.fn(async () => []))
    const adapter = createInjectedAdapter()!
    await expect(adapter.connect()).rejects.toMatchObject({ code: 'no_wallet' })
  })

  it('resolveWalletAdapter caches the resolved adapter and throws no_wallet when absent', async () => {
    vi.stubGlobal('window', {})
    const emptyRef = { current: null as WalletAdapter | null }
    await expect(resolveWalletAdapter(emptyRef)).rejects.toMatchObject({ code: 'no_wallet' })

    installProvider(vi.fn(async () => [USER]))
    const ref = { current: null as WalletAdapter | null }
    const first = await resolveWalletAdapter(ref)
    const second = await resolveWalletAdapter(ref)
    expect(first).toBe(second)
    expect(first.kind).toBe('injected')
  })
})

describe('validateApproveAgentTypedData (SEC-09 WYSIWYS)', () => {
  it('accepts a valid testnet and mainnet ApproveAgent payload matching the DTO', () => {
    expect(() =>
      validateApproveAgentTypedData(validTypedData(), USER.toUpperCase().replace('0X', '0x'), validPrepareDto(), 'testnet'),
    ).not.toThrow()
    expect(() =>
      validateApproveAgentTypedData(
        validTypedData({}, { AsterChain: 'Mainnet', MaxFeeRate: '0.001' }),
        USER,
        validPrepareDto({ max_fee_rate: '0.0010' }),
        'mainnet',
      ),
    ).not.toThrow()
  })

  it.each([
    ['wrong primaryType', validTypedData({}, {}, { primaryType: 'WithdrawAll' }), USER, validPrepareDto(), 'testnet', 'invalid_signature_payload'],
    ['wrong domain name', validTypedData({ name: 'EvilDomain' }), USER, validPrepareDto(), 'testnet', 'invalid_signature_payload'],
    ['wrong chainId', validTypedData({ chainId: 1 }), USER, validPrepareDto(), 'testnet', 'invalid_signature_payload'],
    ['CanWithdraw enabled', validTypedData({}, { CanWithdraw: true }), USER, validPrepareDto(), 'testnet', 'invalid_signature_payload'],
    ['CanSpotTrade enabled', validTypedData({}, { CanSpotTrade: true }), USER, validPrepareDto(), 'testnet', 'invalid_signature_payload'],
    ['CanPerpTrade disabled', validTypedData({}, { CanPerpTrade: false }), USER, validPrepareDto(), 'testnet', 'invalid_signature_payload'],
    ['mismatched User vs connected wallet', validTypedData({}, { User: '0x9999999999999999999999999999999999999999' }), USER, validPrepareDto(), 'testnet', 'wallet_account_mismatch'],
    ['MaxFeeRate zero', validTypedData({}, { MaxFeeRate: '0' }), USER, validPrepareDto({ max_fee_rate: '0' }), 'testnet', 'invalid_signature_payload'],
    ['MaxFeeRate negative', validTypedData({}, { MaxFeeRate: '-0.0001' }), USER, validPrepareDto({ max_fee_rate: '-0.0001' }), 'testnet', 'invalid_signature_payload'],
    ['MaxFeeRate exceeds 0.001 cap', validTypedData({}, { MaxFeeRate: '0.0011' }), USER, validPrepareDto({ max_fee_rate: '0.0011' }), 'testnet', 'invalid_signature_payload'],
    ['MaxFeeRate differs from DTO', validTypedData({}, { MaxFeeRate: '0.0005' }), USER, validPrepareDto({ max_fee_rate: '0.0001' }), 'testnet', 'invalid_signature_payload'],
    ['Builder address tampered', validTypedData({}, { Builder: '0xdeadbeefdeadbeefdeadbeefdeadbeefdeadbeef' }), USER, validPrepareDto(), 'testnet', 'invalid_signature_payload'],
    ['AgentAddress tampered', validTypedData({}, { AgentAddress: '0xdeadbeefdeadbeefdeadbeefdeadbeefdeadbeef' }), USER, validPrepareDto(), 'testnet', 'invalid_signature_payload'],
    ['BuilderName tampered', validTypedData({}, { BuilderName: 'evil-builder' }), USER, validPrepareDto(), 'testnet', 'invalid_signature_payload'],
    ['AsterChain Mainnet on testnet session', validTypedData({}, { AsterChain: 'Mainnet' }), USER, validPrepareDto(), 'testnet', 'invalid_signature_payload'],
    ['AsterChain Testnet on mainnet session', validTypedData({}, { AsterChain: 'Testnet' }), USER, validPrepareDto(), 'mainnet', 'invalid_signature_payload'],
    ['AsterChain unknown string', validTypedData({}, { AsterChain: 'Devnet' }), USER, validPrepareDto(), 'testnet', 'invalid_signature_payload'],
    ['missing message object', { primaryType: 'ApproveAgent', domain: { name: 'AsterSignTransaction', chainId: 56 } }, USER, validPrepareDto(), 'testnet', 'invalid_signature_payload'],
  ])('rejects tampered payload: %s', (_label, typedData, signer, prepare, env, expectedCode) => {
    expect(() => validateApproveAgentTypedData(typedData, signer, prepare, env)).toThrowError(
      expect.objectContaining({ code: expectedCode }),
    )
  })
})

describe('walletconnect seam', () => {
  it('stays disabled until a Reown project id is provided', () => {
    expect(walletConnectProjectId()).toBe('')
  })
})
