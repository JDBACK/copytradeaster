/** Security & contract regression suite covering SEC-03, SEC-04, SEC-09,
 * BuilderWizard already_connected/401, and BuilderAttemptRecovery stability. */

// @vitest-environment jsdom

import '@testing-library/jest-dom/vitest'
import { afterEach, describe, expect, it, vi } from 'vitest'
import { cleanup, fireEvent, render, screen, waitFor } from '@testing-library/react'
import { renderToStaticMarkup } from 'react-dom/server'
import { api, ApiError } from './api'
import { AccountBrand } from './components/ui'
import { BuilderWizard } from './screens/BuilderWizard'
import { BuilderAttemptRecovery } from './screens/BuilderAttemptRecovery'
import * as wallet from './wallet'
import viteConfig from '../vite.config'

const AUTH = { initData: 'signed-test' }
const USER = '0x111111111111111111111111111111111111abcd'

afterEach(() => {
  cleanup()
  vi.restoreAllMocks()
  delete process.env.VITE_DEV_USER_ID
})

describe('SEC-03 dynamic AccountBrand network badge', () => {
  it('renders a distinct mainnet badge, testnet badge, or nothing when unset', () => {
    const mainnet = renderToStaticMarkup(<AccountBrand environment="mainnet" />)
    expect(mainnet).toContain('badge-mainnet')
    expect(mainnet).toContain('Aster mainnet')
    expect(mainnet).not.toContain('testnet')

    const mainnetWithAccount = renderToStaticMarkup(
      <AccountBrand accountMasked="0x1111…abcd" environment="mainnet" />,
    )
    expect(mainnetWithAccount).toContain('badge-mainnet')
    expect(mainnetWithAccount).toContain('0x1111…abcd')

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
    const configFn = viteConfig as unknown as (env: { command: string; mode: string }) => {
      build?: { sourcemap?: boolean }
    }
    const cleanBuild = configFn({ command: 'build', mode: 'production' })
    expect(cleanBuild.build?.sourcemap).toBe(false)

    process.env.VITE_DEV_USER_ID = '900000001'
    expect(() => configFn({ command: 'build', mode: 'production' })).toThrow(/VITE_DEV_USER_ID/)
    expect(() => configFn({ command: 'serve', mode: 'development' })).not.toThrow()
  })
})

describe('BuilderWizard & BuilderAttemptRecovery contracts (P1-FE-CONTRACT)', () => {
  it('routes already_connected from builderPrepare straight to onAlreadyConnected', async () => {
    vi.spyOn(wallet, 'resolveWalletAdapter').mockResolvedValue({
      kind: 'injected',
      connect: async () => USER,
      switchToRegistrationChain: async () => {},
      signTypedData: async () => '0xsig',
    })
    vi.spyOn(api, 'builderPrepare').mockResolvedValue({
      pending_id: null,
      already_connected: true,
    })
    const onAlreadyConnected = vi.fn()
    render(
      <BuilderWizard
        auth={AUTH}
        environment="testnet"
        onConnected={vi.fn()}
        onAlreadyConnected={onAlreadyConnected}
      />,
    )
    fireEvent.click(screen.getByRole('button', { name: 'Подключить кошелёк' }))
    await waitFor(() => expect(onAlreadyConnected).toHaveBeenCalledTimes(1))
  })

  it('routes 401 from BuilderAttemptRecovery to onInvalidSession and survives parent re-renders', async () => {
    const resumeSpy = vi
      .spyOn(api, 'builderResumeAttempt')
      .mockRejectedValueOnce(new ApiError(401, 'invalid_session', 'expired'))
    const onInvalidSession = vi.fn()

    const { rerender } = render(
      <BuilderAttemptRecovery
        auth={AUTH}
        environment="testnet"
        onConnected={() => {}}
        onInvalidSession={onInvalidSession}
      />,
    )
    // Inline arrow prop change on parent re-render must NOT abort/re-fire builderResumeAttempt.
    rerender(
      <BuilderAttemptRecovery
        auth={AUTH}
        environment="testnet"
        onConnected={() => {}}
        onInvalidSession={onInvalidSession}
      />,
    )
    await waitFor(() => expect(onInvalidSession).toHaveBeenCalledTimes(1))
    expect(resumeSpy).toHaveBeenCalledTimes(1)
  })
})
