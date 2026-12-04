// @vitest-environment jsdom
import '@testing-library/jest-dom/vitest'
import { afterEach, describe, expect, it, vi } from 'vitest'
import { cleanup, fireEvent, render, screen, waitFor } from '@testing-library/react'
import { renderToStaticMarkup } from 'react-dom/server'
import { AUTH, deferred, makeStatus, noop } from '../test/fixtures'
import { api, ApiError } from './api'
import { MiniAppResources } from './resources'
import { NestedRoute } from './components/AppShell'
import { SystemStatusScreen, SystemStatusView } from './screens/SystemStatusScreen'
import { TRANSPORT_STALE_WARNING } from './systemStatus'
import type { StatusDTO } from './types'

afterEach(() => {
  cleanup()
  vi.restoreAllMocks()
  delete (window as unknown as { Telegram?: unknown }).Telegram
})

const dto = (o: Partial<StatusDTO> = {}) => makeStatus({ positions_count: 2, ...o })
const mockTelegramClose = () => {
  const close = vi.fn()
  ;(window as unknown as { Telegram?: unknown }).Telegram = { WebApp: { close } }
  return close
}

describe('SystemStatusScreen behavior', () => {
  it('loading keeps geometry with no green healthy placeholder', async () => {
    const gate = deferred<StatusDTO>()
    vi.spyOn(api, 'status').mockReturnValue(gate.promise)
    render(<SystemStatusScreen auth={AUTH} />)
    expect(screen.getByLabelText('Загрузка статуса')).toBeDefined()
    expect(screen.queryByText('Всё работает')).toBeNull()
    gate.resolve(dto())
    await screen.findByText('Всё работает')
  })

  it('initial open runs a real refresh and fresh shows all six rows', async () => {
    const loader = vi.spyOn(api, 'status').mockResolvedValue(dto())
    render(<SystemStatusScreen auth={AUTH} />)
    await screen.findByText('Всё работает')
    expect(loader).toHaveBeenCalledWith(AUTH, true, expect.any(Object))
    for (const label of ['Система', 'Копирование', 'Aster', 'Разрешения', 'Позиции', 'Последняя проверка', 'Подключён', 'Подтверждены']) {
      expect(screen.getByText(label)).toBeDefined()
    }
  })

  it('healthy status has no routine refresh action', async () => {
    const loader = vi.spyOn(api, 'status').mockResolvedValue(dto())
    render(<SystemStatusScreen auth={AUTH} />)
    await screen.findByText('Всё работает')
    expect(loader).toHaveBeenCalledTimes(1)
    expect(screen.queryByRole('button', { name: 'Обновить' })).toBeNull()
  })

  it('uses the live authoritative cache for steady reads but keeps explicit verification strong', async () => {
    const resources = new MiniAppResources(AUTH, 'status-live-cache')
    vi.spyOn(resources, 'getLiveSnapshot').mockReturnValue({ health: 'live', revision: 3, lastUpdatedAt: Date.now(), retrying: false })
    const loader = vi.spyOn(api, 'status').mockResolvedValue(dto())
    render(<SystemStatusScreen auth={AUTH} resources={resources} />)
    await screen.findByText('Всё работает')
    expect(loader.mock.calls[0]?.slice(0, 2)).toEqual([AUTH, false])
    expect(screen.queryByRole('button')).toBeNull()
  })

  it('backend stale keeps values visible with an amber note, never healthy', async () => {
    vi.spyOn(api, 'status').mockResolvedValue(dto({
      state: 'stale', aster_state: 'stale', permissions_state: 'stale',
      age_seconds: 120, reason: 'snapshot_stale', remediation: 'refresh',
    }))
    render(<SystemStatusScreen auth={AUTH} />)
    await screen.findByLabelText('Состояние: Данные устарели')
    expect(screen.getByText('2')).toBeDefined()
    expect(screen.queryByText('Всё работает')).toBeNull()
    expect(screen.getByText('Снимок позиций устарел.')).toBeDefined()
  })

  it('degraded keeps values visible and asks the user for nothing', async () => {
    vi.spyOn(api, 'status').mockResolvedValue(dto({ state: 'degraded', reason: 'system_degraded', remediation: 'refresh' }))
    render(<SystemStatusScreen auth={AUTH} />)
    await screen.findByText('Требуется проверка')
    expect(screen.getByText('Система требует проверки.')).toBeDefined()
    expect(screen.queryByRole('button')).toBeNull()
    expect(screen.queryByText('Всё работает')).toBeNull()
  })

  it('blocked shows the typed reason with exactly one remediation action', async () => {
    const close = mockTelegramClose()
    vi.spyOn(api, 'status').mockResolvedValue(dto({
      state: 'blocked', permissions_state: 'blocked', reason: 'permission_invalid', remediation: 'open_bot',
    }))
    render(<SystemStatusScreen auth={AUTH} />)
    await screen.findByText('Требуется действие')
    expect(screen.getByText('Права подключения отклонены. Продолжите в чате с ботом.')).toBeDefined()
    const buttons = screen.getAllByRole('button')
    expect(buttons).toHaveLength(1)
    expect(buttons[0]).toHaveTextContent('Открыть бота')
    fireEvent.click(buttons[0])
    expect(close).toHaveBeenCalledTimes(1)
  })

  it('unknown remediation never executes', async () => {
    const close = mockTelegramClose()
    vi.spyOn(api, 'status').mockResolvedValue(dto({ state: 'blocked', reason: 'copy_blocked', remediation: 'launch_rocket' as never }))
    render(<SystemStatusScreen auth={AUTH} />)
    await screen.findByText('Требуется действие')
    expect(screen.queryByRole('button')).toBeNull()
    expect(close).not.toHaveBeenCalled()
  })

  it('re-proves aged verification evidence by itself instead of nagging', async () => {
    const loader = vi.spyOn(api, 'status')
      .mockResolvedValueOnce(dto({ permissions_state: 'stale', state: 'ready' }))
      .mockResolvedValue(dto())
    render(<SystemStatusScreen auth={AUTH} />)
    await waitFor(() => expect(loader.mock.calls.length).toBeGreaterThanOrEqual(2))
    expect(loader.mock.calls.every((c) => c[1] === true)).toBe(true)
    await screen.findByText('Подтверждены')
    await new Promise((r) => setTimeout(r, 50))
    expect(loader.mock.calls.length).toBeLessThanOrEqual(3)
  })

  it('a failed first read heals itself without any manual retry', async () => {
    const loader = vi.spyOn(api, 'status')
      .mockRejectedValueOnce(new ApiError(0, 'network_error', 'down'))
      .mockResolvedValueOnce(dto())
    render(<SystemStatusScreen auth={AUTH} />)
    await screen.findByText('Нет связи')
    expect(screen.queryByText('Статус системы', { selector: 'h1' })).toBeDefined()
    expect(screen.queryByRole('button')).toBeNull()
    await screen.findByText('Всё работает')
    expect(loader.mock.calls.length).toBeGreaterThanOrEqual(2)
  })

  it('network failure keeps the snapshot with a transport-stale warning', async () => {
    const resources = new MiniAppResources(AUTH, 'status-reconnect')
    resources.publishConfirmed('status', dto())
    resources.invalidate(['status'])
    const loader = vi.spyOn(api, 'status')
      .mockRejectedValueOnce(new ApiError(0, 'network_error', 'down'))
      .mockResolvedValueOnce(dto())
    const { rerender } = render(<SystemStatusScreen auth={AUTH} resources={resources} foregroundSignal={0} />)
    await screen.findByText(TRANSPORT_STALE_WARNING)
    await waitFor(() => expect(loader.mock.calls.length).toBeGreaterThanOrEqual(1))
    expect(screen.getByText('2')).toBeDefined()
    expect(screen.queryByText('Всё работает')).toBeNull()
    expect(screen.getByText('Данные устарели')).toBeDefined()
    expect(screen.queryByRole('button', { name: 'Обновить' })).toBeNull()

    rerender(<SystemStatusScreen auth={AUTH} resources={resources} foregroundSignal={1} />)
    await screen.findByText('Всё работает')
    expect(loader.mock.calls.length).toBeGreaterThanOrEqual(2)
    expect(screen.queryByText(TRANSPORT_STALE_WARNING)).toBeNull()
  })

  it('marks cached Status as stale while the live transport is down and clears on recovery', async () => {
    const resources = new MiniAppResources(AUTH, 'status-outage')
    resources.publishConfirmed('status', dto())
    const live = { health: 'stale' as 'live' | 'stale', revision: 1, lastUpdatedAt: 0, retrying: true }
    vi.spyOn(resources, 'getLiveSnapshot').mockImplementation(() => live)

    const { rerender } = render(<SystemStatusScreen auth={AUTH} resources={resources} />)
    await screen.findByText('Данные устарели')
    expect(screen.queryByText('Всё работает')).toBeNull()
    expect(screen.queryByText(TRANSPORT_STALE_WARNING)).toBeNull()

    live.health = 'live'
    rerender(<SystemStatusScreen auth={AUTH} resources={resources} />)
    await screen.findByText('Всё работает')
    expect(screen.queryByText(TRANSPORT_STALE_WARNING)).toBeNull()
  })

  it('a late request never overwrites a newer refresh result', async () => {
    const first = deferred<StatusDTO>()
    const second = deferred<StatusDTO>()
    const loader = vi.spyOn(api, 'status').mockReturnValueOnce(first.promise).mockReturnValueOnce(second.promise)
    const { rerender } = render(<SystemStatusScreen auth={AUTH} />)
    rerender(<SystemStatusScreen auth={{ initData: 'other' }} />)
    expect(loader).toHaveBeenCalledTimes(2)

    second.resolve(dto({ positions_count: 7 }))
    await screen.findByText('7')
    first.resolve(dto({ positions_count: 1 }))
    await new Promise((r) => setTimeout(r, 20))
    expect(screen.getByText('7')).toBeDefined()
    expect(screen.queryByText('1')).toBeNull()
  })

  it('diagnostic rows are read-only with no chevrons or hidden actions', () => {
    const html = renderToStaticMarkup(<SystemStatusView dto={dto()} transportStale={false} onOpenBot={noop} />)
    expect(html).not.toContain('settings-chevron')
    const diagnostics = (html.split('aria-label="Диагностика"')[1] ?? '').split('</section>')[0]
    expect(diagnostics).not.toContain('<button')
    expect(diagnostics).not.toContain('<a ')
  })

  it('Builder stays neutral and unverified', async () => {
    vi.spyOn(api, 'status').mockResolvedValue(dto())
    render(<SystemStatusScreen auth={AUTH} />)
    await screen.findByText('Всё работает')
    expect(screen.getByLabelText('Builder: не проверено')).toBeDefined()
    expect(screen.queryByText('Проверено')).toBeNull()
  })

  it('nested system-status renders through the typed stack', async () => {
    vi.spyOn(api, 'status').mockResolvedValue(dto())
    render(<NestedRoute nested={{ kind: 'system-status' }} auth={AUTH} />)
    await screen.findByText('Всё работает')
  })
})
