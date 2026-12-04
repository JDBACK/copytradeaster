// @vitest-environment jsdom
import '@testing-library/jest-dom/vitest'
import { act } from 'react'
import { afterEach, describe, expect, it, vi } from 'vitest'
import { cleanup, fireEvent, render, screen, waitFor } from '@testing-library/react'
import {
  AUTH, deferred, makeAccountBuilder, makePrepare, makeSession, mockWalletAdapter, noop,
} from '../test/fixtures'
import { api, ApiError } from './api'
import { MiniAppResources } from './resources'
import { isAccountBuilderVerified, isBuilderVerified } from './accountBuilder'
import { NestedRoute } from './components/AppShell'
import { SettingsView } from './screens/SettingsScreen'
import { AccountBuilderScreen } from './screens/AccountBuilderScreen'
import { AGENT_EVIDENCE_EXPIRED_NOTE, statusTrust, TRANSPORT_STALE_WARNING } from './systemStatus'
import type { AccountBuilderDTO, BuilderPrepareDTO, ConfirmationDTO, DashboardDTO, MiniAppSessionDTO, StatusDTO } from './types'

afterEach(() => { cleanup(); vi.restoreAllMocks() })

const EXPIRING: Partial<AccountBuilderDTO> = { state: 'expiring', reason: 'agent_expiring', remediation: 'reauthorize' }
const disconnectConfirm = (token: string): ConfirmationDTO => ({ token, action: 'disconnect', account_id: 'tg-7', expires_at: null })
const renderScreen = (onNotConnected = noop, resources?: MiniAppResources) =>
  render(<AccountBuilderScreen auth={AUTH} resources={resources} accountMasked="0xAAAA…BBBB" onNotConnected={onNotConnected} />)

describe('AccountBuilderScreen behavior', () => {
  it('loading keeps geometry with no verified placeholder', async () => {
    const gate = deferred<AccountBuilderDTO>()
    vi.spyOn(api, 'accountBuilder').mockReturnValue(gate.promise)
    renderScreen()
    expect(screen.getByLabelText('Загрузка аккаунта')).toBeDefined()
    expect(screen.queryByText('Builder подтверждён')).toBeNull()
    gate.resolve(makeAccountBuilder())
    await screen.findByText('Builder подтверждён')
  })

  it('verified shows masked identities, fee cap, permissions and expiry', async () => {
    vi.spyOn(api, 'accountBuilder').mockResolvedValue(makeAccountBuilder())
    renderScreen()
    await screen.findByText('Builder подтверждён')
    for (const text of ['0x1111…1111', '0x2222…2222', '0x2576…6EF8', 'copytradeaster', 'Перепроверить разрешения', 'Отключить аккаунт']) {
      expect(screen.getByText(text)).toBeDefined()
    }
    expect(document.body.textContent).not.toContain('0x1111111111111111111111111111111111111111')
    expect(screen.queryByText('Переавторизовать')).toBeNull()
  })

  it('expiring shows reauthorize only from backend remediation', async () => {
    vi.spyOn(api, 'accountBuilder').mockResolvedValue(makeAccountBuilder(EXPIRING))
    renderScreen()
    await screen.findByText('Переавторизовать')
    expect(screen.getByText('Требуется переавторизация')).toBeDefined()
  })

  it('stale preserves the snapshot and never looks verified', async () => {
    vi.spyOn(api, 'accountBuilder').mockResolvedValue(makeAccountBuilder({ state: 'stale', reason: 'transient_unavailable', remediation: 'refresh' }))
    renderScreen()
    await screen.findByText('Данные устарели')
    expect(screen.queryByText('Builder подтверждён')).toBeNull()
    expect(screen.getByText('0x2576…6EF8')).toBeDefined()
    expect(screen.getByText('copytradeaster')).toBeDefined()
  })

  it('cached verified evidence turns amber at the Agent expiry while the screen stays mounted', async () => {
    vi.useFakeTimers()
    try {
      const now = 1_800_000_000_000
      vi.setSystemTime(now)
      const resources = new MiniAppResources(AUTH, 'account-expiry')
      resources.publishConfirmed('accountBuilder', makeAccountBuilder({ agent_expires_at_ms: now + 100 }))
      const renewal = deferred<AccountBuilderDTO>()
      const loader = vi.spyOn(api, 'accountBuilder').mockReturnValue(renewal.promise)

      renderScreen(noop, resources)
      expect(screen.getByText('Builder подтверждён')).toBeDefined()
      expect(loader).not.toHaveBeenCalled()

      await act(async () => { await vi.advanceTimersByTimeAsync(101) })
      expect(screen.queryByText('Builder подтверждён')).toBeNull()
      expect(screen.getByText('Требуется проверка')).toBeDefined()
      expect(screen.getByText(AGENT_EVIDENCE_EXPIRED_NOTE)).toBeDefined()
      expect(screen.queryByText(TRANSPORT_STALE_WARNING)).toBeNull()
      expect(loader).toHaveBeenCalledTimes(1)

      await act(async () => { renewal.resolve(makeAccountBuilder({ agent_expires_at_ms: now + 3_600_000 })) })
      expect(screen.getByText('Builder подтверждён')).toBeDefined()
    } finally {
      vi.useRealTimers()
    }
  })

  it('unavailable, blocked and direct states render honestly', async () => {
    const loader = vi.spyOn(api, 'accountBuilder')
    loader.mockResolvedValueOnce(makeAccountBuilder({ state: 'unavailable', reason: 'snapshot_missing' }))
    const { unmount } = renderScreen()
    await screen.findByText('Проверка недоступна')
    unmount(); cleanup()

    loader.mockResolvedValueOnce(makeAccountBuilder({ state: 'blocked', reason: 'builder_mismatch', remediation: 'reauthorize' }))
    renderScreen()
    await screen.findByText('Требуется переавторизация')
    await screen.findByText('Переавторизовать')
    cleanup()

    loader.mockResolvedValueOnce(makeAccountBuilder({
      identity_source: 'direct', state: 'not_applicable', reason: 'direct_account',
      builder_address_masked: null, builder_name: null, max_fee_rate: null, verified_at: null,
    }))
    renderScreen()
    await screen.findByText('Прямое подключение')
    expect(screen.getByText('Не используется')).toBeDefined()
    expect(screen.getByText('Не требуется')).toBeDefined()
    expect(screen.queryByText('Нет подтверждения')).toBeNull()
    expect(screen.queryByText('Переавторизовать')).toBeNull()
  })

  it('a failed first read heals itself and offers no generic retry button', async () => {
    vi.spyOn(api, 'accountBuilder').mockRejectedValue(new ApiError(0, 'network_error', 'down'))
    renderScreen()
    expect(await screen.findByText('Нет связи')).toBeDefined()
    expect(screen.queryByRole('button', { name: 'Попробовать снова' })).toBeNull()
    expect(screen.queryByRole('button')).toBeNull()
  })

  it('does not repeat the rail outage in its own warning', () => {
    const resources = new MiniAppResources(AUTH, 'builder-outage-voice')
    resources.publishConfirmed('accountBuilder', makeAccountBuilder())
    const live = { health: 'stale' as const, revision: 2, lastUpdatedAt: 1, retrying: true }
    vi.spyOn(resources, 'getLiveSnapshot').mockImplementation(() => live)
    renderScreen(noop, resources)
    expect(screen.queryByText(TRANSPORT_STALE_WARNING)).toBeNull()
    expect(screen.getByText('Builder подтверждён')).toBeDefined()
  })

  it('failed refresh keeps data but drops the verified visual until retry succeeds', async () => {
    const loader = vi.spyOn(api, 'accountBuilder')
      .mockResolvedValueOnce(makeAccountBuilder())
      .mockRejectedValueOnce(new ApiError(0, 'network_error', 'down'))
      .mockResolvedValueOnce(makeAccountBuilder())
    renderScreen()
    await screen.findByText('Builder подтверждён')

    fireEvent.click(screen.getByRole('button', { name: 'Перепроверить разрешения' }))
    await screen.findByText(TRANSPORT_STALE_WARNING)
    expect(screen.getByText('0x2576…6EF8')).toBeDefined()
    expect(screen.queryByText('Builder подтверждён')).toBeNull()
    await screen.findByText('Данные устарели')
    expect(document.querySelector('.status-hero')?.className).toContain('tone-warning')
    expect(document.querySelector('.status-hero')?.className).not.toContain('tone-success')
    expect(loader).toHaveBeenCalledTimes(2)

    fireEvent.click(screen.getByRole('button', { name: 'Перепроверить разрешения' }))
    await screen.findByText('Builder подтверждён')
    expect(screen.queryByText(TRANSPORT_STALE_WARNING)).toBeNull()
    expect(loader).toHaveBeenCalledTimes(3)
    expect(loader).toHaveBeenLastCalledWith(AUTH, true, expect.any(Object))
  })

  it('post-reauthorization refresh is fenced and an explicit later refresh can advance it', async () => {
    const expiring = () => makeAccountBuilder({ ...EXPIRING, builder_name: 'proof-old' })
    const postGate = deferred<AccountBuilderDTO>()
    const loader = vi.spyOn(api, 'accountBuilder')
      .mockResolvedValueOnce(expiring())
      .mockReturnValueOnce(postGate.promise)
      .mockResolvedValueOnce(makeAccountBuilder({ builder_name: 'proof-new' }))
    vi.spyOn(api, 'reauthorizePrepare').mockResolvedValue(makePrepare({ pending_id: 'reauth-1' }))
    vi.spyOn(api, 'reauthorizeSubmit').mockResolvedValue({
      account_id: 'tg-7', account_masked: '0x1111…1111', signer_masked: '0x2222…2222',
      builder_name: 'copytradeaster', max_fee_rate: '0.0001', agent_expires_at_ms: 2_000_000_000_000, paused: true,
    })
    mockWalletAdapter()
    renderScreen()
    await screen.findByText('Требуется переавторизация')

    fireEvent.click(screen.getByRole('button', { name: 'Переавторизовать' }))
    fireEvent.click(await screen.findByRole('button', { name: 'Подписать в кошельке' }))

    const refreshButton = screen.getByRole('button', { name: 'Перепроверить разрешения' })
    await waitFor(() => expect(loader).toHaveBeenCalledTimes(2))
    expect(refreshButton).toBeDisabled()

    postGate.resolve(expiring())
    await waitFor(() => expect(refreshButton).toBeEnabled())
    expect(screen.getByText('proof-old')).toBeDefined()

    fireEvent.click(refreshButton)
    await screen.findByText('proof-new')
    expect(loader).toHaveBeenCalledTimes(3)
  })

  it('duplicate refresh taps never start two mutations', async () => {
    const gate = deferred<AccountBuilderDTO>()
    const loader = vi.spyOn(api, 'accountBuilder').mockResolvedValueOnce(makeAccountBuilder()).mockReturnValue(gate.promise)
    renderScreen()
    await screen.findByText('Builder подтверждён')
    const button = screen.getByRole('button', { name: 'Перепроверить разрешения' })
    fireEvent.click(button)
    fireEvent.click(button)
    expect(loader).toHaveBeenCalledTimes(2)
    gate.resolve(makeAccountBuilder())
    await screen.findByText('Builder подтверждён')
  })

  it('owner lock prevents duplicate reauthorize prepare across Back-style remount while pending', async () => {
    const resources = new MiniAppResources(AUTH, 'reauth-remount')
    resources.publishConfirmed('accountBuilder', makeAccountBuilder(EXPIRING))
    const prepareGate = deferred<BuilderPrepareDTO>()
    const prepare = vi.spyOn(api, 'reauthorizePrepare').mockReturnValue(prepareGate.promise)
    mockWalletAdapter()

    const first = renderScreen(noop, resources)
    fireEvent.click(screen.getByRole('button', { name: 'Переавторизовать' }))
    await waitFor(() => expect(prepare).toHaveBeenCalledTimes(1))
    expect(resources.mutationLocked('account-builder')).toBe(true)
    first.unmount()

    renderScreen(noop, resources)
    const reopened = screen.getByRole('button', { name: 'Переавторизовать' })
    expect(reopened).toBeDisabled()
    fireEvent.click(reopened)
    expect(prepare).toHaveBeenCalledTimes(1)

    prepareGate.resolve(makePrepare({ pending_id: 'reauth-pending' }))
    await waitFor(() => expect(resources.mutationLocked('account-builder')).toBe(false))
  })

  it('owner lock prevents duplicate disconnect begin across remount while pending', async () => {
    const resources = new MiniAppResources(AUTH, 'disconnect-remount')
    resources.publishConfirmed('accountBuilder', makeAccountBuilder())
    const beginGate = deferred<ConfirmationDTO>()
    const begin = vi.spyOn(api, 'beginConfirmation').mockReturnValue(beginGate.promise)

    const first = renderScreen(noop, resources)
    fireEvent.click(screen.getByRole('button', { name: 'Отключить аккаунт' }))
    await waitFor(() => expect(begin).toHaveBeenCalledTimes(1))
    expect(resources.mutationLocked('account-builder')).toBe(true)
    first.unmount()

    renderScreen(noop, resources)
    const reopened = screen.getByRole('button', { name: 'Отключить аккаунт' })
    expect(reopened).toBeDisabled()
    fireEvent.click(reopened)
    expect(begin).toHaveBeenCalledTimes(1)

    beginGate.resolve(disconnectConfirm('tok'))
    await waitFor(() => expect(resources.mutationLocked('account-builder')).toBe(false))
  })

  it('keeps reauthorize submit locked across remount until an ambiguous timeout is reconciled', async () => {
    const resources = new MiniAppResources(AUTH, 'reauth-ambiguous')
    resources.publishConfirmed('accountBuilder', makeAccountBuilder(EXPIRING))
    vi.spyOn(api, 'reauthorizePrepare').mockResolvedValue(makePrepare({ pending_id: 'reauth-ambiguous' }))
    const submit = vi.spyOn(api, 'reauthorizeSubmit').mockRejectedValue(new ApiError(0, 'timeout_error', 'response lost'))
    const reconcile = deferred<AccountBuilderDTO>()
    const accountBuilder = vi.spyOn(api, 'accountBuilder').mockReturnValue(reconcile.promise)
    mockWalletAdapter()

    const first = renderScreen(noop, resources)
    fireEvent.click(screen.getByRole('button', { name: 'Переавторизовать' }))
    fireEvent.click(await screen.findByRole('button', { name: 'Подписать в кошельке' }))
    await waitFor(() => expect(accountBuilder).toHaveBeenCalledTimes(1))
    expect(submit).toHaveBeenCalledTimes(1)
    expect(resources.mutationLocked('account-builder')).toBe(true)

    first.unmount()
    renderScreen(noop, resources)
    const reopened = screen.getByRole('button', { name: 'Переавторизовать' })
    expect(reopened).toBeDisabled()
    fireEvent.click(reopened)
    expect(submit).toHaveBeenCalledTimes(1)

    reconcile.resolve(makeAccountBuilder())
    await screen.findByText('Builder подтверждён')
    await waitFor(() => expect(resources.mutationLocked('account-builder')).toBe(false))
    expect(submit).toHaveBeenCalledTimes(1)
  })

  it('ambiguous reauthorize submit fences a pre-mutation strong attestation before recovery', async () => {
    const resources = new MiniAppResources(AUTH, 'reauth-causal-fence')
    const expiring = makeAccountBuilder(EXPIRING)
    resources.publishConfirmed('accountBuilder', expiring)
    const oldGate = deferred<AccountBuilderDTO>()
    const currentGate = deferred<AccountBuilderDTO>()
    const accountBuilder = vi.spyOn(api, 'accountBuilder')
      .mockReturnValueOnce(oldGate.promise)
      .mockReturnValueOnce(currentGate.promise)
    vi.spyOn(api, 'reauthorizePrepare').mockResolvedValue(makePrepare({ pending_id: 'reauth-causal-fence' }))
    const submit = vi.spyOn(api, 'reauthorizeSubmit').mockRejectedValue(new ApiError(0, 'timeout_error', 'response lost'))
    mockWalletAdapter()

    const oldRead = resources.refresh('accountBuilder', 'strong')
    renderScreen(noop, resources)
    fireEvent.click(screen.getByRole('button', { name: 'Переавторизовать' }))
    fireEvent.click(await screen.findByRole('button', { name: 'Подписать в кошельке' }))
    await waitFor(() => expect(submit).toHaveBeenCalledTimes(1))

    oldGate.resolve(expiring)
    await oldRead
    await waitFor(() => expect(accountBuilder).toHaveBeenCalledTimes(2))
    expect(resources.mutationState('account-builder')).toBe('active')
    expect(screen.getByRole('button', { name: /Подтверждаем|Переавторизовать/ })).toBeDisabled()

    currentGate.resolve(makeAccountBuilder())
    await screen.findByText('Builder подтверждён')
    await waitFor(() => expect(resources.mutationState('account-builder')).toBeNull())
    expect(submit).toHaveBeenCalledTimes(1)
  })

  it('keeps reauthorize fail-closed across remount, then strong attestation recovery admits at most one fresh prepare', async () => {
    const resources = new MiniAppResources(AUTH, 'reauth-double-unknown')
    resources.publishConfirmed('accountBuilder', makeAccountBuilder(EXPIRING))
    const prepare = vi.spyOn(api, 'reauthorizePrepare').mockResolvedValue(makePrepare({ pending_id: 'reauth-double-unknown' }))
    const submit = vi.spyOn(api, 'reauthorizeSubmit').mockRejectedValue(new ApiError(0, 'timeout_error', 'response lost'))
    const accountBuilder = vi.spyOn(api, 'accountBuilder')
      .mockRejectedValueOnce(new ApiError(0, 'network_error', 'verify lost'))
      .mockResolvedValueOnce(makeAccountBuilder(EXPIRING))
    mockWalletAdapter()

    const first = renderScreen(noop, resources)
    fireEvent.click(screen.getByRole('button', { name: 'Переавторизовать' }))
    fireEvent.click(await screen.findByRole('button', { name: 'Подписать в кошельке' }))
    await waitFor(() => expect(accountBuilder).toHaveBeenCalledTimes(1))
    await waitFor(() => expect(resources.mutationLocked('account-builder')).toBe(true))
    expect(submit).toHaveBeenCalledTimes(1)

    first.unmount()
    renderScreen(noop, resources)
    const reopened = screen.getByRole('button', { name: 'Переавторизовать' })
    expect(reopened).toBeDisabled()
    fireEvent.click(reopened)
    expect(submit).toHaveBeenCalledTimes(1)
    expect(resources.mutationState('account-builder')).toBe('unknown')

    const check = screen.getByRole('button', { name: 'Перепроверить разрешения' })
    expect(check).toBeEnabled()
    fireEvent.click(check)
    await waitFor(() => expect(resources.mutationState('account-builder')).toBeNull())
    expect(submit).toHaveBeenCalledTimes(1)
    expect(accountBuilder).toHaveBeenCalledTimes(2)

    const retry = screen.getByRole('button', { name: 'Переавторизовать' })
    fireEvent.click(retry)
    fireEvent.click(retry)
    await waitFor(() => expect(prepare).toHaveBeenCalledTimes(2))
    expect(prepare).toHaveBeenCalledTimes(2)
  })

  it('recovers an unknown disconnect after remount from session truth and routes committed disconnect once', async () => {
    const resources = new MiniAppResources(AUTH, 'disconnect-double-unknown')
    resources.publishConfirmed('accountBuilder', makeAccountBuilder())
    vi.spyOn(api, 'beginConfirmation').mockResolvedValue(disconnectConfirm('disconnect-double-unknown'))
    const confirm = vi.spyOn(api, 'confirmConfirmation').mockRejectedValue(new ApiError(0, 'timeout_error', 'response lost'))
    const session = vi.spyOn(api, 'session')
      .mockRejectedValueOnce(new ApiError(0, 'network_error', 'verify lost'))
      .mockResolvedValueOnce(makeSession({ user_id: 7 }))
    const onNotConnected = vi.fn()

    const first = renderScreen(onNotConnected, resources)
    fireEvent.click(screen.getByRole('button', { name: 'Отключить аккаунт' }))
    await screen.findByText('Отключить аккаунт?')
    fireEvent.click(screen.getByRole('button', { name: 'Подтвердить отключение' }))
    await waitFor(() => expect(resources.mutationState('account-builder')).toBe('unknown'))
    expect(confirm).toHaveBeenCalledTimes(1)
    expect(session).toHaveBeenCalledTimes(1)

    first.unmount()
    renderScreen(onNotConnected, resources)
    expect(screen.getByRole('button', { name: 'Отключить аккаунт' })).toBeDisabled()

    fireEvent.click(screen.getByRole('button', { name: 'Перепроверить разрешения' }))
    await waitFor(() => expect(onNotConnected).toHaveBeenCalledTimes(1))
    expect(session).toHaveBeenCalledTimes(2)
    expect(confirm).toHaveBeenCalledTimes(1)
    expect(resources.mutationState('account-builder')).toBeNull()
  })

  it('keeps disconnect confirm locked until ambiguous transport is reconciled from session state', async () => {
    const resources = new MiniAppResources(AUTH, 'disconnect-ambiguous')
    resources.publishConfirmed('accountBuilder', makeAccountBuilder())
    vi.spyOn(api, 'beginConfirmation').mockResolvedValue(disconnectConfirm('disconnect-ambiguous'))
    const confirm = vi.spyOn(api, 'confirmConfirmation').mockRejectedValue(new ApiError(0, 'network_error', 'response lost'))
    const session = deferred<MiniAppSessionDTO>()
    vi.spyOn(api, 'session').mockReturnValue(session.promise)
    const onNotConnected = vi.fn()

    const first = renderScreen(onNotConnected, resources)
    fireEvent.click(screen.getByRole('button', { name: 'Отключить аккаунт' }))
    await screen.findByText('Отключить аккаунт?')
    fireEvent.click(screen.getByRole('button', { name: 'Подтвердить отключение' }))
    await waitFor(() => expect(resources.mutationLocked('account-builder')).toBe(true))
    expect(confirm).toHaveBeenCalledTimes(1)

    first.unmount()
    renderScreen(onNotConnected, resources)
    const reopened = screen.getByRole('button', { name: 'Отключить аккаунт' })
    expect(reopened).toBeDisabled()
    fireEvent.click(reopened)
    expect(confirm).toHaveBeenCalledTimes(1)

    session.resolve(makeSession({ user_id: 7 }))
    await waitFor(() => expect(onNotConnected).toHaveBeenCalledTimes(1))
    expect(confirm).toHaveBeenCalledTimes(1)
  })

  it('direct disconnect-confirm 401 hard-disposes the shared scope exactly once', async () => {
    const invalidSession = vi.fn()
    const resources = new MiniAppResources(AUTH, 'disconnect-401', invalidSession)
    resources.publishConfirmed('accountBuilder', makeAccountBuilder())
    vi.spyOn(api, 'beginConfirmation').mockResolvedValue(disconnectConfirm('disconnect-401'))
    const confirm = vi.spyOn(api, 'confirmConfirmation').mockRejectedValue(new ApiError(401, 'invalid_session', 'expired'))

    renderScreen(noop, resources)
    fireEvent.click(screen.getByRole('button', { name: 'Отключить аккаунт' }))
    await screen.findByText('Отключить аккаунт?')
    fireEvent.click(screen.getByRole('button', { name: 'Подтвердить отключение' }))

    await waitFor(() => expect(invalidSession).toHaveBeenCalledTimes(1))
    expect(confirm).toHaveBeenCalledTimes(1)
    expect(resources.getSnapshot('accountBuilder').data).toBeNull()
  })

  it('destructive disconnect requires confirmation and returns to onboarding', async () => {
    vi.spyOn(api, 'accountBuilder').mockResolvedValue(makeAccountBuilder())
    const begin = vi.spyOn(api, 'beginConfirmation').mockResolvedValue(disconnectConfirm('tok'))
    const confirm = vi.spyOn(api, 'confirmConfirmation').mockResolvedValue({} as DashboardDTO)
    const onNotConnected = vi.fn()
    renderScreen(onNotConnected)

    await screen.findByText('Builder подтверждён')
    fireEvent.click(screen.getByRole('button', { name: 'Отключить аккаунт' }))
    await screen.findByText('Отключить аккаунт?')
    expect(screen.getByText(/не отзывается/)).toBeDefined()
    expect(begin).toHaveBeenCalledWith(AUTH, 'disconnect')

    fireEvent.click(screen.getByRole('button', { name: 'Подтвердить отключение' }))
    await screen.findByText('Builder подтверждён')
    expect(confirm).toHaveBeenCalledTimes(1)
    expect(onNotConnected).toHaveBeenCalledTimes(1)
  })

  it('settings row opens the nested Account + Builder screen', () => {
    const onOpen = vi.fn()
    render(
      <SettingsView
        dashboard={{ copy_state: 'paused', system_state: 'ready', account_masked: '0xAAAA…BBBB', notification_enabled: true, is_admin: false } as DashboardDTO}
        accountMasked="0xAAAA…BBBB"
        onOpen={onOpen}
      />,
    )
    fireEvent.click(screen.getByRole('button', { name: /Подключение Aster/ }))
    expect(onOpen).toHaveBeenCalledWith({ kind: 'account-builder' })
  })

  it('nested route renders the screen and root tabs stay exactly four', async () => {
    vi.spyOn(api, 'accountBuilder').mockResolvedValue(makeAccountBuilder())
    render(<NestedRoute nested={{ kind: 'account-builder' }} auth={AUTH} />)
    await screen.findByText('Builder подтверждён')
    const { ROOT_TABS } = await import('./navigation')
    expect(ROOT_TABS).toEqual(['home', 'positions', 'activity', 'settings'])
  })

  it('one authoritative verdict feeds Account, Home and System Status', () => {
    expect(isAccountBuilderVerified(makeAccountBuilder())).toBe(true)
    expect(isBuilderVerified({ builder_verified: true } as DashboardDTO)).toBe(true)
    expect(statusTrust({ builder_verified: true } as StatusDTO).find((i) => i.key === 'builder')?.done).toBe(true)
    expect(isBuilderVerified({ builder_verified: false } as DashboardDTO)).toBe(false)
    expect(statusTrust({ builder_verified: false } as StatusDTO).find((i) => i.key === 'builder')?.done).toBe(false)
    expect(isAccountBuilderVerified(makeAccountBuilder({ state: 'stale' }))).toBe(false)
  })

  it('rejects reauthorization when connected wallet address does not match message.User (SEC-09)', async () => {
    const resources = new MiniAppResources(AUTH, 'reauth-wrong-wallet')
    resources.publishConfirmed('accountBuilder', makeAccountBuilder(EXPIRING))
    vi.spyOn(api, 'reauthorizePrepare').mockResolvedValue(makePrepare({ pending_id: 'reauth-wrong' }))
    const submit = vi.spyOn(api, 'reauthorizeSubmit')
    mockWalletAdapter('0x9999000000000000000000000000000000009999')

    render(<AccountBuilderScreen auth={AUTH} resources={resources} environment="testnet" onNotConnected={noop} />)
    fireEvent.click(screen.getByRole('button', { name: 'Переавторизовать' }))
    await screen.findByText(/Переавторизация не выполнена/)
    expect(screen.getByText(/wallet_account_mismatch/)).toBeDefined()
    expect(submit).not.toHaveBeenCalled()
  })

  it('automatically resolves unknown reauthorize lock with strong read on healthy live WS (P0-FE-LOCK)', async () => {
    const resources = new MiniAppResources(AUTH, 'reauth-lock-strong')
    resources.publishConfirmed('accountBuilder', makeAccountBuilder(EXPIRING))
    const release = resources.acquireMutation('account-builder')
    expect(resources.markMutationUnknown('account-builder', 'account-reauthorize')).toBe(true)
    release?.()
    vi.spyOn(resources, 'getLiveSnapshot').mockReturnValue({ health: 'live', revision: 3, lastUpdatedAt: Date.now(), retrying: false })
    const loader = vi.spyOn(api, 'accountBuilder').mockResolvedValue(makeAccountBuilder())

    resources.invalidate(['accountBuilder'])
    renderScreen(noop, resources)
    await waitFor(() => expect(loader).toHaveBeenCalledWith(AUTH, true, expect.any(Object)))
    await waitFor(() => expect(resources.mutationState('account-builder')).toBeNull())
  })
})
