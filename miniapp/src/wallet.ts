/** EVM wallet adapter: one interface, two transports.
 *
 * - `createInjectedAdapter` — EIP-1193 `window.ethereum` (Chrome + MetaMask,
 *   the local dev / desktop-browser acceptance path).
 * - `createWalletConnectAdapter` — WalletConnect v2 relay for Telegram
 *   webviews, which never inject a provider.  Built on
 *   `@walletconnect/ethereum-provider`; activated only when a Reown project
 *   id is provided at build time (`VITE_WC_PROJECT_ID`) — the code ships,
 *   the owner registers the free project id when mobile acceptance starts.
 *
 * Registration signatures always use EIP-712 domain chainId 56 (BSC), even on
 * testnet — mirrors the official Aster demo. */

import type { BuilderPrepareDTO } from './types'

export const REGISTRATION_CHAIN_ID = 56
export const REGISTRATION_CHAIN_HEX = '0x38'
export const MAX_ABSOLUTE_BUILDER_FEE_RATE = 0.001

const EVM_ADDRESS_RE = /^0x[0-9a-fA-F]{40}$/
const DECIMAL_RATE_RE = /^\d+(?:\.\d+)?$/

const BSC_PARAMS = {
  chainId: REGISTRATION_CHAIN_HEX,
  chainName: 'BNB Smart Chain',
  nativeCurrency: { name: 'BNB', symbol: 'BNB', decimals: 18 },
  rpcUrls: ['https://bsc-dataseed.binance.org'],
  blockExplorerUrls: ['https://bscscan.com'],
}

interface EIP1193Provider {
  request(args: { method: string; params?: unknown[] | object }): Promise<unknown>
  on?(event: string, handler: (...args: never[]) => void): void
  removeListener?(event: string, handler: (...args: never[]) => void): void
}

export type WalletErrorCode =
  | 'wallet_rejected'
  | 'wrong_network'
  | 'no_wallet'
  | 'wallet_unavailable'
  | 'wallet_account_mismatch'
  | 'invalid_signature_payload'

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

function isRecord(value: unknown): value is Record<string, unknown> {
  return value !== null && typeof value === 'object' && !Array.isArray(value)
}

/** Mask an EVM address identically to backend onboarding/models.py:mask_address. */
export function maskEvmAddress(address: string): string {
  if (!address) return '<empty>'
  if (address.length <= 12) return '0x***'
  return `${address.slice(0, 6)}…${address.slice(-4)}`
}

function parsePositiveDecimalRate(raw: unknown): number | null {
  if (typeof raw !== 'string') return null
  const text = raw.trim()
  if (!DECIMAL_RATE_RE.test(text)) return null
  const value = Number(text)
  if (!Number.isFinite(value) || value <= 0) return null
  return value
}

function normalizedRateString(raw: string): string {
  const [head, tail = ''] = raw.trim().split('.')
  const cleanHead = head.replace(/^0+(?=\d)/, '') || '0'
  const cleanTail = tail.replace(/0+$/, '')
  return cleanTail ? `${cleanHead}.${cleanTail}` : cleanHead
}

function maskedAddressMatches(fullAddress: string, masked: string | null | undefined): boolean {
  if (!masked) return false
  return maskEvmAddress(fullAddress).toLowerCase() === masked.trim().toLowerCase()
}

export interface ApproveAgentPrepareShape
  extends Pick<
    BuilderPrepareDTO,
    'user_masked' | 'agent_masked' | 'builder_masked' | 'builder_name' | 'max_fee_rate'
  > {
  masked_signer_address?: string | null
}

/** SEC-09 WYSIWYS guard: verify every safety-critical EIP-712 ApproveAgent field
 * before forwarding server-supplied typedData to eth_signTypedData_v4. */
export function validateApproveAgentTypedData(
  typedData: unknown,
  signerAddress: string,
  prepareDto: ApproveAgentPrepareShape,
  expectedEnvironment?: string | null,
): void {
  if (!EVM_ADDRESS_RE.test(signerAddress)) {
    throw new WalletError('wallet_account_mismatch')
  }
  if (!isRecord(typedData)) {
    throw new WalletError('invalid_signature_payload')
  }
  if (typedData.primaryType !== 'ApproveAgent') {
    throw new WalletError('invalid_signature_payload')
  }
  const domain = typedData.domain
  const message = typedData.message
  if (!isRecord(domain) || !isRecord(message)) {
    throw new WalletError('invalid_signature_payload')
  }
  if (domain.name !== 'AsterSignTransaction' || Number(domain.chainId) !== REGISTRATION_CHAIN_ID) {
    throw new WalletError('invalid_signature_payload')
  }
  if (
    message.CanWithdraw !== false ||
    message.CanSpotTrade !== false ||
    message.CanPerpTrade !== true
  ) {
    throw new WalletError('invalid_signature_payload')
  }

  const msgUser = message.User
  if (typeof msgUser !== 'string' || !EVM_ADDRESS_RE.test(msgUser)) {
    throw new WalletError('invalid_signature_payload')
  }
  if (msgUser.toLowerCase() !== signerAddress.toLowerCase()) {
    throw new WalletError('wallet_account_mismatch')
  }
  if (prepareDto.user_masked && !maskedAddressMatches(msgUser, prepareDto.user_masked)) {
    throw new WalletError('invalid_signature_payload')
  }

  const msgRate = parsePositiveDecimalRate(message.MaxFeeRate)
  const dtoRate = parsePositiveDecimalRate(prepareDto.max_fee_rate)
  if (
    msgRate === null ||
    dtoRate === null ||
    msgRate > MAX_ABSOLUTE_BUILDER_FEE_RATE ||
    dtoRate > MAX_ABSOLUTE_BUILDER_FEE_RATE ||
    normalizedRateString(String(message.MaxFeeRate)) !==
      normalizedRateString(String(prepareDto.max_fee_rate))
  ) {
    throw new WalletError('invalid_signature_payload')
  }

  const msgBuilder = message.Builder
  if (
    typeof msgBuilder !== 'string' ||
    !EVM_ADDRESS_RE.test(msgBuilder) ||
    !maskedAddressMatches(msgBuilder, prepareDto.builder_masked)
  ) {
    throw new WalletError('invalid_signature_payload')
  }

  const expectedAgentMasked = prepareDto.agent_masked ?? prepareDto.masked_signer_address
  const msgAgent = message.AgentAddress
  if (
    typeof msgAgent !== 'string' ||
    !EVM_ADDRESS_RE.test(msgAgent) ||
    !maskedAddressMatches(msgAgent, expectedAgentMasked)
  ) {
    throw new WalletError('invalid_signature_payload')
  }

  if (
    typeof message.BuilderName !== 'string' ||
    !message.BuilderName.trim() ||
    !prepareDto.builder_name ||
    message.BuilderName !== prepareDto.builder_name
  ) {
    throw new WalletError('invalid_signature_payload')
  }

  const msgChain = message.AsterChain
  if (msgChain !== 'Mainnet' && msgChain !== 'Testnet') {
    throw new WalletError('invalid_signature_payload')
  }
  const env = expectedEnvironment?.trim().toLowerCase()
  if (env === 'mainnet' && msgChain !== 'Mainnet') {
    throw new WalletError('invalid_signature_payload')
  }
  if (env === 'testnet' && msgChain !== 'Testnet') {
    throw new WalletError('invalid_signature_payload')
  }
}

/** Resolve and cache the active EVM wallet adapter (injected first, then WalletConnect). */
export async function resolveWalletAdapter(
  cacheRef: { current: WalletAdapter | null },
): Promise<WalletAdapter> {
  if (cacheRef.current) return cacheRef.current
  const injected = createInjectedAdapter()
  if (injected) {
    cacheRef.current = injected
    return injected
  }
  const wcProjectId = walletConnectProjectId()
  if (wcProjectId) {
    const wc = await createWalletConnectAdapter(wcProjectId)
    cacheRef.current = wc
    return wc
  }
  throw new WalletError('no_wallet')
}

function isRejected(err: unknown): boolean {
  const code = (err as { code?: number })?.code
  return code === 4001 || code === -32000
}

function asProviderError(err: unknown): WalletError {
  const code = (err as { code?: number })?.code
  if (isRejected(err)) return new WalletError('wallet_rejected', err)
  if (code === 4902) return new WalletError('wrong_network', err)
  return new WalletError('wallet_unavailable', err)
}

// --- injected (EIP-1193) ------------------------------------------------------

export function createInjectedAdapter(): WalletAdapter | null {
  const ethereum = (window as { ethereum?: EIP1193Provider }).ethereum
  if (!ethereum) return null
  const provider: EIP1193Provider = ethereum

  async function switchToRegistrationChain(): Promise<void> {
    try {
      await provider.request({
        method: 'wallet_switchEthereumChain',
        params: [{ chainId: REGISTRATION_CHAIN_HEX }],
      })
    } catch (err) {
      const code = (err as { code?: number })?.code
      if (code === 4902) {
        await provider.request({ method: 'wallet_addEthereumChain', params: [BSC_PARAMS] })
        return
      }
      if (isRejected(err)) throw new WalletError('wallet_rejected', err)
      throw asProviderError(err)
    }
  }

  return {
    kind: 'injected',
    async connect() {
      try {
        const accounts = (await provider.request({
          method: 'eth_requestAccounts',
        })) as string[]
        if (!accounts?.length) throw new WalletError('no_wallet')
        return accounts[0]
      } catch (err) {
        if (err instanceof WalletError) throw err
        throw asProviderError(err)
      }
    },
    switchToRegistrationChain,
    async signTypedData(address, typedData) {
      try {
        return (await provider.request({
          method: 'eth_signTypedData_v4',
          params: [address, JSON.stringify(typedData)],
        })) as string
      } catch (err) {
        if (err instanceof WalletError) throw err
        throw asProviderError(err)
      }
    },
  }
}

// --- WalletConnect (Telegram webviews) ---------------------------------------

export function walletConnectProjectId(): string {
  return (import.meta.env.VITE_WC_PROJECT_ID as string | undefined)?.trim() ?? ''
}

export async function createWalletConnectAdapter(projectId: string): Promise<WalletAdapter> {
  const { EthereumProvider } = await import('@walletconnect/ethereum-provider')
  const provider = await EthereumProvider.init({
    projectId,
    metadata: {
      name: 'ASTER COPY',
      description: 'Копитрейд-кабинет Aster: подключение Agent + Builder',
      url: window.location.origin,
      icons: [`${window.location.origin}/miniapp/favicon.svg`],
    },
    showQrModal: true,
    chains: [REGISTRATION_CHAIN_ID],
    methods: ['eth_requestAccounts', 'eth_signTypedData_v4', 'wallet_switchEthereumChain'],
    events: ['chainChanged', 'accountsChanged'],
  })

  return {
    kind: 'walletconnect',
    async connect() {
      try {
        // WC requires an explicit connect(): it opens the wallet-choice
        // modal / QR and resolves once the wallet approves the session.
        // eth_requestAccounts before connect() throws
        // "Please call connect() before request()".
        await provider.connect()
        const accounts = provider.accounts as string[]
        if (!accounts?.length) throw new WalletError('no_wallet')
        return accounts[0]
      } catch (err) {
        if (err instanceof WalletError) throw err
        throw asProviderError(err)
      }
    },
    async switchToRegistrationChain() {
      // Many mobile wallets switch chains inside their own UI; the request is
      // best-effort because the EIP-712 domain chainId (56) does not have to
      // match the wallet's active network for the signature to be valid.
      try {
        await provider.request({
          method: 'wallet_switchEthereumChain',
          params: [{ chainId: REGISTRATION_CHAIN_HEX }],
        })
      } catch {
        /* keep going: signing does not require the switch to succeed */
      }
    },
    async signTypedData(address, typedData) {
      try {
        return (await provider.request({
          method: 'eth_signTypedData_v4',
          params: [address, JSON.stringify(typedData)],
        })) as string
      } catch (err) {
        if (err instanceof WalletError) throw err
        throw asProviderError(err)
      }
    },
    async disconnect() {
      try {
        await provider.disconnect()
      } catch {
        /* already disconnected */
      }
    },
  }
}
