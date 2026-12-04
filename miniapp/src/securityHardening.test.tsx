// @vitest-environment jsdom
import '@testing-library/jest-dom/vitest'
import { afterEach, describe, expect, it, vi } from 'vitest'
import { cleanup, fireEvent, render, screen, waitFor } from '@testing-library/react'
import { renderToStaticMarkup } from 'react-dom/server'
import { AUTH, makePrepare, mockWalletAdapter, noop, TEST_USER } from '../test/fixtures'
import { api, ApiError } from './api'
import { AccountBrand } from './components/ui'
import { BuilderWizard } from './screens/BuilderWizard'
import { BuilderAttemptRecovery } from './screens/BuilderAttemptRecovery'
import viteConfig from '../vite.config'

afterEach(() => { cleanup(); vi.restoreAllMocks(); delete process.env.VITE_DEV_USER_ID })

describe('SEC-03 dynamic AccountBrand network badge', () => {
  it('renders a distinct mainnet badge, testnet badge, or nothing when unset', () => {
    const mainnet = renderToStaticMarkup(<AccountBrand environment="mainnet" />)
    expect(mainnet).toContain('badge-mainnet')
    expect(mainnet).toContain('Aster mainnet')
    expect(mainnet).not.toContain('testnet')

    const withAccount = renderToStaticMarkup(<AccountBrand accountMasked="0x1111…abcd" environment="mainnet" />)
    expect(withAccount).toContain('badge-mainnet')
    expect(withAccount).toContain('0x1111…abcd')

    const testnet = renderToStaticMarkup(<AccountBrand environment="testnet" />)
    expect(testnet).toContain('badge-testnet')
    expect(testnet).toContain('Aster testnet')

    const unset = renderToStaticMarkup(<AccountBrand />)
    expect(unset).not.toContain('Aster testnet')
    expect(unset).not.toContain('Aster mainnet')
  })
})

describe('SEC-04 vite production build guard', () => {
  it('throws during build when VITE_DEV_USER_ID is set and keeps sourcemap disabled', () => {
    const configFn = viteConfig as unknown as (env: { command: string; mode: string }) => { build?: { sourcemap?: boolean } }
    expect(configFn({ command: 'build', mode: 'production' }).build?.sourcemap).toBe(false)
    process.env.VITE_DEV_USER_ID = '900000001'
    expect(() => configFn({ command: 'build', mode: 'production' })).toThrow(/VITE_DEV_USER_ID/)
    expect(() => configFn({ command: 'serve', mode: 'development' })).not.toThrow()
  })
})

describe('BuilderWizard & BuilderAttemptRecovery contracts', () => {
  it('routes already_connected from builderPrepare straight to onAlreadyConnected', async () => {
    mockWalletAdapter(TEST_USER)
    vi.spyOn(api, 'builderPrepare').mockResolvedValue({ pending_id: null, already_connected: true })
    const onAlreadyConnected = vi.fn()
    render(<BuilderWizard auth={AUTH} environment="testnet" onConnected={vi.fn()} onAlreadyConnected={onAlreadyConnected} />)
    fireEvent.click(screen.getByRole('button', { name: 'Подключить кошелёк' }))
    await waitFor(() => expect(onAlreadyConnected).toHaveBeenCalledTimes(1))
  })

  it('offers Повторить проверку calling builderResumeAttempt without re-signing on approval_status_unknown', async () => {
    const signTypedData = vi.fn(async () => '0xsig')
    mockWalletAdapter(TEST_USER, { signTypedData })
    vi.spyOn(api, 'builderPrepare').mockResolvedValue(makePrepare())
    vi.spyOn(api, 'builderSubmit').mockRejectedValueOnce(new ApiError(502, 'approval_status_unknown', 'unknown'))
    const onboarded = {
      account_id: 'tg-1', account_masked: '0x1111…1111', signer_masked: '0x2222…2222',
      builder_name: 'copytradeaster', max_fee_rate: '0.0001', agent_expires_at_ms: 2_000_000_000_000,
      paused: true, position_mode: 'one_way', available_usdt: '100',
    }
    const resumeSpy = vi.spyOn(api, 'builderResumeAttempt').mockResolvedValueOnce(onboarded)
    const onConnected = vi.fn()

    render(<BuilderWizard auth={AUTH} environment="testnet" onConnected={onConnected} />)
    fireEvent.click(screen.getByRole('button', { name: 'Подключить кошелёк' }))
    fireEvent.click(await screen.findByRole('button', { name: 'Подписать авторизацию' }))

    const retryBtn = await screen.findByRole('button', { name: 'Повторить проверку' })
    expect(screen.queryByRole('button', { name: 'Подписать авторизацию' })).toBeNull()
    expect(signTypedData).toHaveBeenCalledTimes(1)

    fireEvent.click(retryBtn)
    await waitFor(() => expect(onConnected).toHaveBeenCalledWith(onboarded))
    expect(resumeSpy).toHaveBeenCalledTimes(1)
    expect(signTypedData).toHaveBeenCalledTimes(1)
  })

  it.each(['timeout_error', 'network_error'] as const)(
    'passes 45s timeout to builderSubmit and switches to Повторить проверку on %s without re-signing',
    async (code) => {
      const signTypedData = vi.fn(async () => '0xsig')
      mockWalletAdapter(TEST_USER, { signTypedData })
      vi.spyOn(api, 'builderPrepare').mockResolvedValue(makePrepare())
      const submitSpy = vi.spyOn(api, 'builderSubmit').mockRejectedValueOnce(new ApiError(0, code, code))
      const onboarded = {
        account_id: 'tg-1', account_masked: '0x1111…1111', signer_masked: '0x2222…2222',
        builder_name: 'copytradeaster', max_fee_rate: '0.0001', agent_expires_at_ms: 2_000_000_000_000,
        paused: true, position_mode: 'one_way', available_usdt: '100',
      }
      const resumeSpy = vi.spyOn(api, 'builderResumeAttempt').mockResolvedValueOnce(onboarded)
      const onConnected = vi.fn()

      render(<BuilderWizard auth={AUTH} environment="testnet" onConnected={onConnected} />)
      fireEvent.click(screen.getByRole('button', { name: 'Подключить кошелёк' }))
      fireEvent.click(await screen.findByRole('button', { name: 'Подписать авторизацию' }))

      const retryBtn = await screen.findByRole('button', { name: 'Повторить проверку' })
      expect(submitSpy).toHaveBeenCalledWith(AUTH, 'pid', '0xsig', { timeoutMs: 45_000 })
      expect(screen.queryByRole('button', { name: 'Подписать авторизацию' })).toBeNull()
      expect(signTypedData).toHaveBeenCalledTimes(1)

      fireEvent.click(retryBtn)
      await waitFor(() => expect(onConnected).toHaveBeenCalledWith(onboarded))
      expect(resumeSpy).toHaveBeenCalledWith(AUTH, { timeoutMs: 45_000 })
      expect(signTypedData).toHaveBeenCalledTimes(1)
    },
  )

  it('returns to wallet with Начать заново on approval_unknown and restores signing on approval_signature_required', async () => {
    for (const [code, expectedButton, forbiddenButton] of [
      ['approval_unknown', 'Начать заново', 'Подписать авторизацию'],
      ['approval_signature_required', 'Подписать авторизацию', 'Повторить проверку'],
    ] as const) {
      cleanup()
      vi.restoreAllMocks()
      mockWalletAdapter(TEST_USER, { signTypedData: vi.fn(async () => '0xsig') })
      vi.spyOn(api, 'builderPrepare').mockResolvedValue(makePrepare())
      vi.spyOn(api, 'builderSubmit').mockRejectedValueOnce(new ApiError(502, 'approval_status_unknown', 'unknown'))
      vi.spyOn(api, 'builderResumeAttempt').mockRejectedValueOnce(new ApiError(409, code, code))

      render(<BuilderWizard auth={AUTH} environment="testnet" onConnected={vi.fn()} />)
      fireEvent.click(screen.getByRole('button', { name: 'Подключить кошелёк' }))
      fireEvent.click(await screen.findByRole('button', { name: 'Подписать авторизацию' }))
      fireEvent.click(await screen.findByRole('button', { name: 'Повторить проверку' }))

      expect(await screen.findByRole('button', { name: expectedButton })).toBeInTheDocument()
      expect(screen.queryByRole('button', { name: forbiddenButton })).toBeNull()
    }
  })

  it('routes 401 from BuilderAttemptRecovery to onInvalidSession and survives parent re-renders', async () => {
    const resumeSpy = vi.spyOn(api, 'builderResumeAttempt').mockRejectedValueOnce(new ApiError(401, 'invalid_session', 'expired'))
    const onInvalidSession = vi.fn()
    const { rerender } = render(<BuilderAttemptRecovery auth={AUTH} environment="testnet" onConnected={noop} onInvalidSession={onInvalidSession} />)
    rerender(<BuilderAttemptRecovery auth={AUTH} environment="testnet" onConnected={() => {}} onInvalidSession={onInvalidSession} />)
    await waitFor(() => expect(onInvalidSession).toHaveBeenCalledTimes(1))
    expect(resumeSpy).toHaveBeenCalledTimes(1)
  })
})
