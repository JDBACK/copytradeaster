// @vitest-environment jsdom
import '@testing-library/jest-dom/vitest'
import { act } from 'react'
import { afterEach, describe, expect, it, vi } from 'vitest'
import { cleanup, fireEvent, render, screen, waitFor } from '@testing-library/react'
import { AUTH, deferred, installJsdomPolyfills, makeRisk } from '../test/fixtures'
import { RiskScreen } from './screens/RiskScreen'
import { api, ApiError } from './api'
import { MiniAppResources } from './resources'
import type { RiskDTO } from './types'

installJsdomPolyfills()
afterEach(() => { cleanup(); vi.restoreAllMocks() })

async function renderReady(server = makeRisk()): Promise<void> {
  vi.spyOn(api, 'risk').mockResolvedValue(server)
  render(<RiskScreen auth={AUTH} />)
  await screen.findByRole('button', { name: /сохранить/i })
}

describe('RiskScreen behavior (tap → dirty → save)', () => {
  it('tap selects, save sends exactly one POST, server response becomes confirmed + toast', async () => {
    await renderReady()
    expect(screen.getByRole('button', { name: /сохранить/i })).toBeDisabled()
    fireEvent.click(screen.getByRole('radio', { name: '3,0%' }))
    expect(screen.getByRole('button', { name: /сохранить 3,0%/i })).toBeEnabled()
    expect(screen.getByText(/после 3,0%/i)).toBeDefined()

    const setter = vi.spyOn(api, 'setRiskPercent').mockResolvedValue(makeRisk({ risk_percent: '0.03' }))
    const saveBtn = screen.getByRole('button', { name: /сохранить 3,0%/i })
    fireEvent.click(saveBtn)
    fireEvent.click(saveBtn)
    await screen.findByText(/сохранено · 3,0%/i)

    expect(setter).toHaveBeenCalledTimes(1)
    expect(setter).toHaveBeenCalledWith(AUTH, '0.03')
    expect(screen.getByRole('button', { name: /сохранить/i })).toBeDisabled()
    expect(screen.getByText(/сейчас 3,0%/i)).toBeDefined()
  })

  it('failed save keeps the confirmed value and shows no toast', async () => {
    await renderReady()
    fireEvent.click(screen.getByRole('radio', { name: '2,0%' }))
    vi.spyOn(api, 'setRiskPercent').mockRejectedValue(new ApiError(500, 'network_error', 'net down'))

    fireEvent.click(screen.getByRole('button', { name: /сохранить 2,0%/i }))
    await screen.findByText(/настройка не изменилась/i)
    expect(screen.queryByText(/сохранено/i)).toBeNull()
    expect(screen.getByText(/сейчас 1,0%/i)).toBeDefined()
    expect(screen.getByRole('button', { name: /сохранить 2,0%/i })).toBeEnabled()
  })

  it('routes a direct mutation 401 through the session resource hard boundary', async () => {
    const onInvalidSession = vi.fn()
    const resources = new MiniAppResources(AUTH, 'risk-invalid-session', onInvalidSession)
    resources.publishConfirmed('risk', makeRisk())
    vi.spyOn(api, 'setRiskPercent').mockRejectedValue(new ApiError(401, 'unauthorized', 'expired session'))

    render(<RiskScreen auth={AUTH} resources={resources} />)
    fireEvent.click(screen.getByRole('radio', { name: '2,0%' }))
    fireEvent.click(screen.getByRole('button', { name: /сохранить 2,0%/i }))
    await act(async () => {})
    expect(onInvalidSession).toHaveBeenCalledTimes(1)
    expect(resources.getSnapshot('risk').data).toBeNull()
    expect(resources.mutationLocked('risk')).toBe(false)
    expect(screen.queryByText(/настройка не изменилась/i)).toBeNull()
  })

  it('freezes the ruler while the save POST is in flight', async () => {
    await renderReady()
    fireEvent.click(screen.getByRole('radio', { name: '2,0%' }))
    const gate = deferred<RiskDTO>()
    const setter = vi.spyOn(api, 'setRiskPercent').mockReturnValue(gate.promise)
    fireEvent.click(screen.getByRole('button', { name: /сохранить 2,0%/i }))

    for (const tick of screen.getAllByRole('radio')) expect(tick).toBeDisabled()
    expect(screen.getByRole('radiogroup')).toHaveAttribute('aria-disabled', 'true')

    gate.resolve(makeRisk({ risk_percent: '0.02' }))
    await screen.findByText(/сохранено · 2,0%/i)
    expect(setter).toHaveBeenCalledTimes(1)
    for (const tick of screen.getAllByRole('radio')) expect(tick).not.toBeDisabled()
  })

  it('drops scroll/settle work scheduled just before the save POST locks the ruler', async () => {
    await renderReady()
    fireEvent.click(screen.getByRole('radio', { name: '2,0%' }))
    await new Promise((r) => setTimeout(r, 200))

    const gate = deferred<RiskDTO>()
    const setter = vi.spyOn(api, 'setRiskPercent').mockReturnValue(gate.promise)
    fireEvent.scroll(screen.getByRole('radiogroup'))
    fireEvent.click(screen.getByRole('button', { name: /сохранить 2,0%/i }))

    await act(async () => { await new Promise((r) => setTimeout(r, 250)) })
    expect(screen.getByText(/после 2,0%/i)).toBeDefined()
    expect(screen.queryByText(/после 0,5%/i)).toBeNull()
    gate.resolve(makeRisk({ risk_percent: '0.02' }))
    await screen.findByText(/сохранено · 2,0%/i)
    expect(setter).toHaveBeenCalledTimes(1)
    expect(setter).toHaveBeenCalledWith(AUTH, '0.02')
  })

  it('legacy stored value off the grid shows the banner and asks for an explicit save', async () => {
    const setter = vi.spyOn(api, 'setRiskPercent').mockResolvedValue(makeRisk({ risk_percent: '0.01' }))
    await renderReady(makeRisk({ risk_percent: '0.012' }))

    expect(screen.getByText(/такое значение больше недоступно/i)).toBeDefined()
    expect(screen.getByText(/сейчас 1,2%/i)).toBeDefined()
    expect(setter).not.toHaveBeenCalled()
    const save = screen.getByRole('button', { name: /сохранить 1,0%/i })
    expect(save).toBeEnabled()

    fireEvent.click(save)
    await screen.findByText(/сохранено · 1,0%/i)
    expect(setter).toHaveBeenCalledTimes(1)
    expect(setter).toHaveBeenCalledWith(AUTH, '0.01')
    expect(screen.queryByText(/больше недоступно/i)).toBeNull()
  })

  it('preserves a dirty draft across an external policy update and blocks an invalid selection', async () => {
    const resources = new MiniAppResources(AUTH, 'risk-policy-conflict')
    resources.publishConfirmed('risk', makeRisk())
    render(<RiskScreen auth={AUTH} resources={resources} />)
    await screen.findByRole('button', { name: /сохранить/i })

    fireEvent.click(screen.getByRole('radio', { name: '3,0%' }))
    expect(screen.getByText(/после 3,0%/i)).toBeDefined()
    await act(async () => { resources.publishConfirmed('risk', makeRisk({ max: '0.02', presets: ['0.01', '0.02'] })) })
    expect(screen.getByText(/параметры риска изменились на сервере/i)).toBeDefined()
    expect(screen.getByText(/после 3,0%/i)).toBeDefined()
    expect(screen.getByRole('button', { name: /сохранить 3,0%/i })).toBeDisabled()
  })

  it('retains double-unknown Risk across remount until authoritative recovery without replay', async () => {
    const resources = new MiniAppResources(AUTH, 'risk-double-unknown')
    const onSaved = vi.fn()
    resources.publishConfirmed('risk', makeRisk())
    const setter = vi.spyOn(api, 'setRiskPercent').mockRejectedValue(new ApiError(0, 'timeout_error', 'response lost'))
    const reader = vi.spyOn(api, 'risk')
      .mockRejectedValueOnce(new ApiError(0, 'network_error', 'verify lost'))
      .mockResolvedValueOnce(makeRisk())

    const first = render(<RiskScreen auth={AUTH} resources={resources} onSaved={onSaved} />)
    fireEvent.click(screen.getByRole('radio', { name: '2,0%' }))
    fireEvent.click(screen.getByRole('button', { name: /сохранить 2,0%/i }))
    await waitFor(() => expect(resources.mutationState('risk')).toBe('unknown'))
    expect(setter).toHaveBeenCalledTimes(1)
    first.unmount()

    render(<RiskScreen auth={AUTH} resources={resources} onSaved={onSaved} />)
    expect(screen.getByRole('button', { name: /сохранение/i })).toBeDisabled()
    await waitFor(() => expect(reader).toHaveBeenCalledTimes(2), { timeout: 3000 })
    await waitFor(() => expect(resources.mutationState('risk')).toBeNull())
    expect(setter).toHaveBeenCalledTimes(1)
    expect(onSaved).toHaveBeenCalledTimes(1)
    expect(screen.getByRole('button', { name: /сохранить/i })).toBeDisabled()
  })

  it('does not block a save for a routine revalidation, but does during an outage', async () => {
    const resources = new MiniAppResources(AUTH, 'risk-stale-honesty')
    resources.publishConfirmed('risk', makeRisk())
    resources.invalidate(['risk'])
    vi.spyOn(api, 'risk').mockReturnValue(new Promise<RiskDTO>(() => {}))
    vi.spyOn(resources, 'getLiveSnapshot').mockReturnValue({ health: 'live', revision: 1, lastUpdatedAt: Date.now(), retrying: false })
    const first = render(<RiskScreen auth={AUTH} resources={resources} />)
    expect(screen.queryByText(/данные требуют проверки перед сохранением/i)).toBeNull()
    first.unmount()

    const offline = new MiniAppResources(AUTH, 'risk-offline-honesty')
    offline.publishConfirmed('risk', makeRisk())
    vi.spyOn(offline, 'getLiveSnapshot').mockReturnValue({ health: 'stale', revision: 1, lastUpdatedAt: 0, retrying: true })
    const staleRender = render(<RiskScreen auth={AUTH} resources={offline} />)
    expect(screen.queryByText(/данные требуют проверки перед сохранением/i)).toBeNull()
    fireEvent.click(screen.getByRole('radio', { name: '2,0%' }))
    expect(screen.getByRole('button', { name: /сохранить 2,0%/i })).toBeDisabled()
    staleRender.unmount()

    const readFailed = new MiniAppResources(AUTH, 'risk-read-error-honesty')
    readFailed.publishConfirmed('risk', makeRisk())
    vi.spyOn(readFailed, 'getLiveSnapshot').mockReturnValue({ health: 'live', revision: 2, lastUpdatedAt: Date.now(), retrying: false })
    vi.spyOn(api, 'risk').mockRejectedValueOnce(new ApiError(0, 'network_error', 'offline'))
    await readFailed.refresh('risk', 'strong').catch(() => {})
    render(<RiskScreen auth={AUTH} resources={readFailed} />)
    expect(screen.getByText(/данные требуют проверки перед сохранением/i)).toBeDefined()
    fireEvent.click(screen.getByRole('radio', { name: '2,0%' }))
    expect(screen.getByRole('button', { name: /сохранить 2,0%/i })).toBeDisabled()
  })
})
