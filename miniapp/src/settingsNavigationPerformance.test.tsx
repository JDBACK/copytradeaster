// @vitest-environment jsdom
import '@testing-library/jest-dom/vitest'
import { useState } from 'react'
import { afterEach, describe, expect, it, vi } from 'vitest'
import { act, cleanup, fireEvent, render, screen, waitFor } from '@testing-library/react'
import {
  AUTH, deferred, installJsdomPolyfills, makeAccountBuilder, makeDashboard,
  makeNotifications, makeRisk, makeStatus, noop,
} from '../test/fixtures'
import { api, ApiError } from './api'
import { NestedRoute } from './components/AppShell'
import type { NestedScreen } from './navigation'
import { MiniAppResources } from './resources'
import { AccountBuilderScreen } from './screens/AccountBuilderScreen'
import { SettingsScreen } from './screens/SettingsScreen'
import { SystemStatusScreen } from './screens/SystemStatusScreen'
import type { AccountBuilderDTO, DashboardDTO, NotificationSettingsDTO, RiskDTO, StatusDTO } from './types'

installJsdomPolyfills()
afterEach(() => { cleanup(); vi.restoreAllMocks() })

const dash = (o: Partial<DashboardDTO> = {}) => makeDashboard({
  account_masked: '0xAAAA…BBBB', signer_masked: '0x1111…2222', open_positions: 1, ...o,
})

function SettingsHarness({ resources }: { resources: MiniAppResources }) {
  const [nested, setNested] = useState<NestedScreen | null>(null)
  return (
    <>
      <div hidden={nested !== null}>
        <SettingsScreen auth={AUTH} resources={resources} accountMasked="0xAAAA…BBBB" onOpen={setNested} onNotConnected={noop} active={nested === null} warm />
      </div>
      {nested && (
        <>
          <NestedRoute nested={nested} auth={AUTH} resources={resources} accountMasked="0xAAAA…BBBB" onNotConnected={noop} />
          <button type="button" onClick={() => setNested(null)}>Test back</button>
        </>
      )}
    </>
  )
}

describe('Settings G2 navigation performance', () => {
  it('hidden warm Settings triggers zero nested speculative reads', async () => {
    const resources = new MiniAppResources(AUTH, 'hidden-settings')
    resources.publishConfirmed('dashboard', dash())
    const risk = vi.spyOn(api, 'risk').mockResolvedValue(makeRisk())
    const notifications = vi.spyOn(api, 'notifications').mockResolvedValue(makeNotifications())
    const status = vi.spyOn(api, 'status').mockResolvedValue(makeStatus())
    const accountBuilder = vi.spyOn(api, 'accountBuilder').mockResolvedValue(makeAccountBuilder())

    render(<SettingsScreen auth={AUTH} resources={resources} onOpen={noop} onNotConnected={noop} active={false} warm />)
    await screen.findByText('Настройки копирования')
    await act(async () => {})
    expect(risk).not.toHaveBeenCalled()
    expect(notifications).not.toHaveBeenCalled()
    expect(status).not.toHaveBeenCalled()
    expect(accountBuilder).not.toHaveBeenCalled()
  })

  it('first real Settings activation starts at most two speculative reads and keeps every prefetch weak', async () => {
    const resources = new MiniAppResources(AUTH, 'active-settings')
    resources.publishConfirmed('dashboard', dash())
    const riskGate = deferred<RiskDTO>()
    const notifGate = deferred<NotificationSettingsDTO>()
    const statusGate = deferred<StatusDTO>()
    const accountGate = deferred<AccountBuilderDTO>()
    const risk = vi.spyOn(api, 'risk').mockReturnValue(riskGate.promise)
    const notifications = vi.spyOn(api, 'notifications').mockReturnValue(notifGate.promise)
    const status = vi.spyOn(api, 'status').mockReturnValue(statusGate.promise)
    const accountBuilder = vi.spyOn(api, 'accountBuilder').mockReturnValue(accountGate.promise)

    const { rerender } = render(<SettingsScreen auth={AUTH} resources={resources} onOpen={noop} onNotConnected={noop} active={false} warm />)
    await screen.findByText('Настройки копирования')
    rerender(<SettingsScreen auth={AUTH} resources={resources} onOpen={noop} onNotConnected={noop} active warm />)
    await waitFor(() => { expect(risk).toHaveBeenCalledTimes(1); expect(notifications).toHaveBeenCalledTimes(1) })
    expect(status).not.toHaveBeenCalled()
    expect(accountBuilder).not.toHaveBeenCalled()

    await act(async () => { riskGate.resolve(makeRisk()); notifGate.resolve(makeNotifications()); await Promise.resolve() })
    await waitFor(() => { expect(status).toHaveBeenCalledTimes(1); expect(accountBuilder).toHaveBeenCalledTimes(1) })
    expect(status).toHaveBeenLastCalledWith(AUTH, false, expect.any(Object))
    expect(accountBuilder).toHaveBeenLastCalledWith(AUTH, false, expect.any(Object))
    expect(status.mock.calls.every((c) => c[1] === false)).toBe(true)
    expect(accountBuilder.mock.calls.every((c) => c[1] === false)).toBe(true)
    statusGate.resolve(makeStatus())
    accountGate.resolve(makeAccountBuilder())
  })

  it('an early nested click joins or prioritizes the target without a duplicate read', async () => {
    const resources = new MiniAppResources(AUTH, 'early-click')
    resources.publishConfirmed('dashboard', dash())
    const riskGate = deferred<RiskDTO>()
    const notifGate = deferred<NotificationSettingsDTO>()
    const accountGate = deferred<AccountBuilderDTO>()
    const risk = vi.spyOn(api, 'risk').mockReturnValue(riskGate.promise)
    vi.spyOn(api, 'notifications').mockReturnValue(notifGate.promise)
    vi.spyOn(api, 'status').mockResolvedValue(makeStatus())
    const accountBuilder = vi.spyOn(api, 'accountBuilder').mockReturnValue(accountGate.promise)

    render(<SettingsHarness resources={resources} />)
    await waitFor(() => expect(risk).toHaveBeenCalledTimes(1))
    expect(accountBuilder).not.toHaveBeenCalled()

    fireEvent.click(screen.getByRole('button', { name: /Подключение Aster/ }))
    await waitFor(() => expect(accountBuilder).toHaveBeenCalledTimes(1))
    expect(accountBuilder).toHaveBeenLastCalledWith(AUTH, false, expect.any(Object))
    expect(screen.getByLabelText('Загрузка аккаунта')).toBeInTheDocument()

    accountGate.resolve(makeAccountBuilder())
    await screen.findByText('Builder подтверждён')
    expect(accountBuilder).toHaveBeenCalledTimes(1)
    riskGate.resolve(makeRisk())
    notifGate.resolve(makeNotifications())
  })

  it('cached Risk and Notifications revisits inside TTL paint immediately with no new read or skeleton', async () => {
    const resources = new MiniAppResources(AUTH, 'cached-nested')
    resources.publishConfirmed('dashboard', dash())
    const risk = vi.spyOn(api, 'risk').mockResolvedValue(makeRisk())
    const notifications = vi.spyOn(api, 'notifications').mockResolvedValue(makeNotifications())
    vi.spyOn(api, 'status').mockResolvedValue(makeStatus())
    vi.spyOn(api, 'accountBuilder').mockResolvedValue(makeAccountBuilder())

    await resources.ensure('risk', { strength: 'weak' })
    await resources.ensure('notifications', { strength: 'weak' })
    render(<SettingsHarness resources={resources} />)
    await screen.findByText('Настройки копирования')

    for (let i = 0; i < 2; i += 1) {
      fireEvent.click(screen.getByRole('button', { name: /риск на сделку/i }))
      expect(screen.getByText('Риск на Stop', { selector: 'h1' })).toBeInTheDocument()
      expect(screen.queryByLabelText('Загрузка настроек риска')).toBeNull()
      expect(risk).toHaveBeenCalledTimes(1)
      fireEvent.click(screen.getByRole('button', { name: 'Test back' }))

      fireEvent.click(screen.getByRole('button', { name: /уведомления/i }))
      expect(screen.getByText('Уведомления', { selector: 'h1' })).toBeInTheDocument()
      expect(screen.queryByLabelText('Загрузка настроек уведомлений')).toBeNull()
      expect(notifications).toHaveBeenCalledTimes(1)
      fireEvent.click(screen.getByRole('button', { name: 'Test back' }))
    }
  })

  it('cached Settings stays visible but never shows fresh green status while Dashboard refresh is stale or failed', async () => {
    const resources = new MiniAppResources(AUTH, 'settings-stale-truth')
    resources.publishConfirmed('dashboard', dash())
    vi.spyOn(api, 'risk').mockResolvedValue(makeRisk())
    vi.spyOn(api, 'notifications').mockResolvedValue(makeNotifications())
    vi.spyOn(api, 'status').mockResolvedValue(makeStatus())
    vi.spyOn(api, 'accountBuilder').mockResolvedValue(makeAccountBuilder())
    const refreshGate = deferred<DashboardDTO>()
    const dashboardRead = vi.spyOn(api, 'dashboard').mockReturnValue(refreshGate.promise)

    render(<SettingsScreen auth={AUTH} resources={resources} onOpen={noop} onNotConnected={noop} active warm />)
    expect(screen.getByText('Всё работает')).toBeInTheDocument()

    act(() => resources.invalidate(['dashboard']))
    await waitFor(() => expect(dashboardRead).toHaveBeenCalledTimes(1))
    expect(screen.getByText('Настройки копирования')).toBeInTheDocument()
    expect(screen.queryByLabelText('Загрузка настроек')).toBeNull()
    expect(screen.getByText('Всё работает')).toBeInTheDocument()
    expect(screen.queryByText('Данные устарели')).toBeNull()

    await act(async () => { refreshGate.reject(new ApiError(500, 'network_error', 'down')); await Promise.resolve() })
    expect(screen.getByText('Настройки копирования')).toBeInTheDocument()
    expect(screen.queryByLabelText('Загрузка настроек')).toBeNull()
    expect(screen.queryByText('Всё работает')).toBeNull()
    expect(screen.getByText('Данные устарели')).toBeInTheDocument()
  })

  it('fresh strong Status avoids an implicit read and exposes no routine refresh action', () => {
    const resources = new MiniAppResources(AUTH, 'status-refresh')
    resources.publishConfirmed('status', makeStatus())
    const status = vi.spyOn(api, 'status').mockResolvedValue(makeStatus())
    render(<SystemStatusScreen auth={AUTH} resources={resources} />)
    expect(screen.getByText('Всё работает')).toBeInTheDocument()
    expect(status).not.toHaveBeenCalled()
    expect(screen.queryByRole('button', { name: 'Обновить' })).toBeNull()
  })

  it('AccountBuilder stays weak on cached entry and uses refresh=true only after explicit recheck', async () => {
    const resources = new MiniAppResources(AUTH, 'account-refresh')
    const accountBuilder = vi.spyOn(api, 'accountBuilder')
      .mockResolvedValueOnce(makeAccountBuilder())
      .mockResolvedValueOnce(makeAccountBuilder({ builder_name: 'copytradeaster-new' }))

    await resources.ensure('accountBuilder', { strength: 'weak' })
    expect(accountBuilder).toHaveBeenCalledTimes(1)
    expect(accountBuilder.mock.calls[0]?.[1]).toBe(false)

    render(<AccountBuilderScreen auth={AUTH} resources={resources} accountMasked="0xAAAA…BBBB" onNotConnected={noop} />)
    expect(screen.getByText('Builder подтверждён')).toBeInTheDocument()
    expect(accountBuilder).toHaveBeenCalledTimes(1)

    fireEvent.click(screen.getByRole('button', { name: 'Перепроверить разрешения' }))
    await screen.findByText('copytradeaster-new')
    expect(accountBuilder).toHaveBeenCalledTimes(2)
    expect(accountBuilder.mock.calls.map((c) => c[1])).toEqual([false, true])
  })
})
