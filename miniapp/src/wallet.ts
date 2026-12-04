import { isRecord } from './api'
import type { BuilderPrepareDTO } from './types'

// Aster registration signatures always use EIP-712 domain chainId 56 (BSC), even on testnet.
export const REGISTRATION_CHAIN_ID = 56
export const REGISTRATION_CHAIN_HEX = '0x38'
export const MAX_ABSOLUTE_BUILDER_FEE_RATE = 0.001

const EVM_ADDRESS_RE = /^0x[0-9a-fA-F]{40}$/
const DECIMAL_RATE_RE = /^\d+(?:\.\d+)?$/
const BSC_PARAMS = {
  chainId: REGISTRATION_CHAIN_HEX, chainName: 'BNB Smart Chain',
  nativeCurrency: { name: 'BNB', symbol: 'BNB', decimals: 18 },
  rpcUrls: ['https://bsc-dataseed.binance.org'], blockExplorerUrls: ['https://bscscan.com'],
}

interface EIP1193Provider { request(args: { method: string; params?: unknown[] | object }): Promise<unknown> }

export type WalletErrorCode =
  | 'wallet_rejected' | 'wrong_network' | 'no_wallet'
  | 'wallet_unavailable' | 'wallet_account_mismatch' | 'invalid_signature_payload'

export class WalletError extends Error {
  readonly code: WalletErrorCode
  constructor(code: WalletErrorCode, cause?: unknown) {
    super(code)
    this.code = code
    this.cause = cause
  }
}

export interface WalletAdapter {
  readonly kind: 'injected' | 'walletconnect'
  connect(): Promise<string>
  switchToRegistrationChain(): Promise<void>
  signTypedData(address: string, typedData: unknown): Promise<string>
  disconnect?(): Promise<void>
}

export const maskEvmAddress = (address: string): string =>
  !address ? '<empty>' : address.length <= 12 ? '0x***' : `${address.slice(0, 6)}…${address.slice(-4)}`

function parsePositiveDecimalRate(raw: unknown): number | null {
  if (typeof raw !== 'string' || !DECIMAL_RATE_RE.test(raw.trim())) return null
  const value = Number(raw.trim())
  return Number.isFinite(value) && value > 0 ? value : null
}

function normalizedRateString(raw: string): string {
  const [head, tail = ''] = raw.trim().split('.')
  const cleanHead = head.replace(/^0+(?=\d)/, '') || '0'
  const cleanTail = tail.replace(/0+$/, '')
  return cleanTail ? `${cleanHead}.${cleanTail}` : cleanHead
}

const maskedAddressMatches = (full: string, masked: string | null | undefined): boolean =>
  Boolean(masked) && maskEvmAddress(full).toLowerCase() === masked!.trim().toLowerCase()

export interface ApproveAgentPrepareShape
  extends Pick<BuilderPrepareDTO, 'user_masked' | 'agent_masked' | 'builder_masked' | 'builder_name' | 'max_fee_rate'> {
  masked_signer_address?: string | null
}

function assertValid(ok: boolean, code: WalletErrorCode = 'invalid_signature_payload'): asserts ok {
  if (!ok) throw new WalletError(code)
}

export function validateApproveAgentTypedData(
  typedData: unknown,
  signerAddress: string,
  prepareDto: ApproveAgentPrepareShape,
  expectedEnvironment?: string | null,
): void {
  assertValid(EVM_ADDRESS_RE.test(signerAddress), 'wallet_account_mismatch')
  assertValid(isRecord(typedData) && typedData.primaryType === 'ApproveAgent')
  const { domain, message } = typedData
  assertValid(isRecord(domain) && isRecord(message))
  assertValid(domain.name === 'AsterSignTransaction' && Number(domain.chainId) === REGISTRATION_CHAIN_ID)
  assertValid(message.CanWithdraw === false && message.CanSpotTrade === false && message.CanPerpTrade === true)

  const msgUser = message.User
  assertValid(typeof msgUser === 'string' && EVM_ADDRESS_RE.test(msgUser))
  assertValid(msgUser.toLowerCase() === signerAddress.toLowerCase(), 'wallet_account_mismatch')
  assertValid(!prepareDto.user_masked || maskedAddressMatches(msgUser, prepareDto.user_masked))

  const msgRate = parsePositiveDecimalRate(message.MaxFeeRate)
  const dtoRate = parsePositiveDecimalRate(prepareDto.max_fee_rate)
  assertValid(
    msgRate !== null && dtoRate !== null &&
    msgRate <= MAX_ABSOLUTE_BUILDER_FEE_RATE && dtoRate <= MAX_ABSOLUTE_BUILDER_FEE_RATE &&
    normalizedRateString(String(message.MaxFeeRate)) === normalizedRateString(String(prepareDto.max_fee_rate)),
  )

  const msgBuilder = message.Builder
  assertValid(typeof msgBuilder === 'string' && EVM_ADDRESS_RE.test(msgBuilder) && maskedAddressMatches(msgBuilder, prepareDto.builder_masked))
  const msgAgent = message.AgentAddress
  assertValid(typeof msgAgent === 'string' && EVM_ADDRESS_RE.test(msgAgent) && maskedAddressMatches(msgAgent, prepareDto.agent_masked ?? prepareDto.masked_signer_address))
  assertValid(typeof message.BuilderName === 'string' && Boolean(message.BuilderName.trim()) && Boolean(prepareDto.builder_name) && message.BuilderName === prepareDto.builder_name)

  const msgChain = message.AsterChain
  assertValid(msgChain === 'Mainnet' || msgChain === 'Testnet')
  const env = expectedEnvironment?.trim().toLowerCase()
  assertValid(env !== 'mainnet' || msgChain === 'Mainnet')
  assertValid(env !== 'testnet' || msgChain === 'Testnet')
}

export async function resolveWalletAdapter(cacheRef: { current: WalletAdapter | null }): Promise<WalletAdapter> {
  if (cacheRef.current) return cacheRef.current
  const injected = createInjectedAdapter()
  if (injected) return (cacheRef.current = injected)
  const wcProjectId = walletConnectProjectId()
  if (wcProjectId) return (cacheRef.current = await createWalletConnectAdapter(wcProjectId))
  throw new WalletError('no_wallet')
}

function asProviderError(err: unknown): WalletError {
  if (err instanceof WalletError) return err
  const code = (err as { code?: number })?.code
  if (code === 4001 || code === -32000) return new WalletError('wallet_rejected', err)
  if (code === 4902) return new WalletError('wrong_network', err)
  return new WalletError('wallet_unavailable', err)
}

async function withProviderError<T>(run: () => Promise<T>): Promise<T> {
  try { return await run() } catch (err) { throw asProviderError(err) }
}

const signTypedDataWith = (provider: EIP1193Provider, address: string, typedData: unknown) =>
  withProviderError(async () => (await provider.request({
    method: 'eth_signTypedData_v4', params: [address, JSON.stringify(typedData)],
  })) as string)

export function createInjectedAdapter(): WalletAdapter | null {
  const provider = (window as { ethereum?: EIP1193Provider }).ethereum
  if (!provider) return null
  return {
    kind: 'injected',
    connect: () => withProviderError(async () => {
      const accounts = (await provider.request({ method: 'eth_requestAccounts' })) as string[]
      if (!accounts?.length) throw new WalletError('no_wallet')
      return accounts[0]
    }),
    async switchToRegistrationChain() {
      try {
        await provider.request({ method: 'wallet_switchEthereumChain', params: [{ chainId: REGISTRATION_CHAIN_HEX }] })
      } catch (err) {
        if ((err as { code?: number })?.code === 4902) {
          await provider.request({ method: 'wallet_addEthereumChain', params: [BSC_PARAMS] })
          return
        }
        throw asProviderError(err)
      }
    },
    signTypedData: (address, typedData) => signTypedDataWith(provider, address, typedData),
  }
}

export const walletConnectProjectId = (): string =>
  (import.meta.env.VITE_WC_PROJECT_ID as string | undefined)?.trim() ?? ''

export async function createWalletConnectAdapter(projectId: string): Promise<WalletAdapter> {
  const { EthereumProvider } = await import('@walletconnect/ethereum-provider')
  const provider = await EthereumProvider.init({
    projectId,
    metadata: {
      name: 'ASTER COPY', description: 'Копитрейд-кабинет Aster: подключение Agent + Builder',
      url: window.location.origin, icons: [`${window.location.origin}/miniapp/favicon.svg`],
    },
    showQrModal: true,
    chains: [REGISTRATION_CHAIN_ID],
    methods: ['eth_requestAccounts', 'eth_signTypedData_v4', 'wallet_switchEthereumChain'],
    events: ['chainChanged', 'accountsChanged'],
  })
  return {
    kind: 'walletconnect',
    // WalletConnect requires connect() before any request() call.
    connect: () => withProviderError(async () => {
      await provider.connect()
      const accounts = provider.accounts as string[]
      if (!accounts?.length) throw new WalletError('no_wallet')
      return accounts[0]
    }),
    async switchToRegistrationChain() {
      try { await provider.request({ method: 'wallet_switchEthereumChain', params: [{ chainId: REGISTRATION_CHAIN_HEX }] }) }
      catch {}
    },
    signTypedData: (address, typedData) => signTypedDataWith(provider, address, typedData),
    async disconnect() { try { await provider.disconnect() } catch {} },
  }
}
