// @vitest-environment jsdom
import '@testing-library/jest-dom/vitest'
import { act, StrictMode } from 'react'
import { afterEach, describe, expect, it, vi } from 'vitest'
import { cleanup, fireEvent, render, screen, waitFor } from '@testing-library/react'
import {
  AUTH, applyLiveUpdate, deferred, installBackButton, installJsdomPolyfills, installTelegramSession,
  makeAccountBuilder, makeActivityFeed, makeDashboard, makeNotifications, makePosition,
  makePositionPage, makeRisk, makeSession, noop,
} from '../test/fixtures'
import { api, ApiError } from './api'
import App from './App'
import { AppShell } from './components/AppShell'
import { ActivityScreen } from './screens/ActivityScreen'
import { HOME_REVALIDATE_MS, HomeScreen } from './screens/HomeScreen'
import { PositionsScreen } from './screens/PositionsScreen'
import { SettingsScreen } from './screens/SettingsScreen'
import { ACTIVITY_REVALIDATE_MS, MiniAppResources } from './resources'
import { RESUME_CONFIRM_BODY, RESUME_CONFIRM_FLAT_BODY } from './home'
import type {
  ActivityFeedPage, ActivityItemDTO, ActivityPageDTO, DashboardDTO,
  NotificationSettingsDTO, PositionPageDTO, ResumeContextDTO, RiskDTO,
} from './types'

installJsdomPolyfills()
afterEach(() => {
  cleanup()
  vi.restoreAllMocks()
  delete (window as unknown as { Telegram?: unknown }).Telegram
})

const dash = (o: Partial<DashboardDTO> = {}) => makeDashboard({ snapshot_captured_at: null, ...o })
const posPage = (o: Partial<PositionPageDTO> = {}) => makePositionPage({ positions: [makePosition()], count: 1, ...o })
const emptyPos = () => makePositionPage()
const activityItem = (o: Partial<ActivityItemDTO> = {}): ActivityItemDTO => ({
  category: 'trade', title: 'Открыта позиция BTCUSDT', status: 'completed',
  symbol: 'BTCUSDT', occurred_at: '2026-09-02T12:41:00+00:00', pending_age: null, remediation: null, ...o,
})
const activityPage = (o: Partial<ActivityPageDTO> = {}): ActivityFeedPage => makeActivityFeed({
  items: (o.items ?? [activityItem()]).map((item) => ({
    event_ref: item.title, text: item.title, kind: item.category === 'system' ? 'SYSTEM_STATUS' : 'OPENED',
    trade_ref: null, occurred_at: item.occurred_at ?? '2026-09-02T12:41:00+00:00', facts: {},
  })),
  next_cursor: o.has_next ? 'next-page' : null,
})
const emptyActivity = () => activityPage({ items: [], has_next: false })
const isHidden = (el: Element | null) => !!el?.closest('div[hidden]')
const tabButton = (name: string) => screen.getByRole('button', { name })
const connectedSession = () => makeSession({ connection_state: 'connected', account_connected: true, account_masked: '0xABC…DEF' })

function stubBaseShell(d = dash(), p = emptyPos(), a = emptyActivity()) {
  return {
    dashboardSpy: vi.spyOn(api, 'dashboard').mockResolvedValue(d),
    positionsSpy: vi.spyOn(api, 'positions').mockResolvedValue(p),
    activitySpy: vi.spyOn(api, 'activityFeed').mockResolvedValue(a),
  }
}

describe('AppShell keep-alive', () => {
  it('startup budget is session-free shell: one shared dashboard + positions + activity', async () => {
    const { dashboardSpy, positionsSpy, activitySpy } = stubBaseShell(dash(), posPage(), activityPage())
    render(<AppShell auth={AUTH} onNotConnected={noop} />)

    await screen.findByRole('heading', { name: 'PnL открытых позиций' })
    await screen.findByText('Настройки копирования')
    await screen.findByText('Открыта позиция BTCUSDT')
    expect(dashboardSpy).toHaveBeenCalledTimes(1)
    expect(positionsSpy).toHaveBeenCalledTimes(1)
    expect(activitySpy).toHaveBeenCalledTimes(1)

    for (const [tab, marker] of [
      ['Позиции', 'Открытые 1'], ['Активность', 'Открыта позиция BTCUSDT'],
      ['Настройки', 'Настройки копирования'], ['Главная', 'PnL открытых позиций'],
    ] as const) {
      fireEvent.click(tabButton(tab))
      expect(isHidden(await screen.findByText(marker))).toBe(false)
    }
    for (const label of ['Загрузка состояния', 'Загрузка позиций', 'Загрузка журнала', 'Загрузка настроек']) {
      expect(screen.queryByLabelText(label)).toBeNull()
    }
    expect(dashboardSpy).toHaveBeenCalledTimes(1)
    expect(positionsSpy).toHaveBeenCalledTimes(1)
    expect(activitySpy).toHaveBeenCalledTimes(1)
  })

  it('Activity keeps filter, items and page across a Settings detour', async () => {
    const activitySpy = vi.spyOn(api, 'activityFeed')
      .mockResolvedValueOnce(activityPage({ items: [activityItem({ title: 'Системная проверка A', category: 'system' })], has_next: false }))
      .mockResolvedValueOnce(activityPage({ items: [activityItem({ title: 'Сделка B открыта' })], has_next: true }))
      .mockResolvedValueOnce(activityPage({ items: [activityItem({ title: 'Сделка C закрыта' })], has_next: false }))
    vi.spyOn(api, 'dashboard').mockResolvedValue(dash())
    vi.spyOn(api, 'positions').mockResolvedValue(emptyPos())
    render(<AppShell auth={AUTH} onNotConnected={noop} />)

    fireEvent.click(tabButton('Активность'))
    await screen.findByText('Системная проверка A')
    fireEvent.click(screen.getByRole('tab', { name: 'Сделки' }))
    await screen.findByText('Сделка B открыта')
    fireEvent.click(screen.getByRole('button', { name: 'Показать ещё' }))
    await screen.findByText('Сделка C закрыта')
    expect(screen.queryByRole('button', { name: 'Показать ещё' })).toBeNull()
    expect(activitySpy.mock.calls[2]?.[2]).toBe('next-page')

    fireEvent.click(tabButton('Настройки'))
    await screen.findByText('Настройки копирования')
    fireEvent.click(tabButton('Активность'))
    await screen.findByText('Сделка B открыта')
    expect(screen.getByText('Сделка C закрыта')).toBeDefined()
    expect(screen.queryByRole('button', { name: 'Показать ещё' })).toBeNull()
    expect(screen.getByRole('tab', { name: 'Сделки' }).getAttribute('aria-selected')).toBe('true')
    expect(activitySpy).toHaveBeenCalledTimes(3)
  })

  it('restores the per-tab scroll position on return', async () => {
    stubBaseShell(dash(), posPage())
    render(<AppShell auth={AUTH} onNotConnected={noop} />)
    await screen.findByRole('heading', { name: 'PnL открытых позиций' })
    const scroller = document.querySelector('.shell-content') as HTMLElement
    scroller.scrollTop = 142
    fireEvent.click(tabButton('Позиции'))
    await screen.findByText('Открытые 1')
    fireEvent.click(tabButton('Главная'))
    await screen.findByRole('heading', { name: 'PnL открытых позиций' })
    expect(scroller.scrollTop).toBe(142)
  })

  it('a nested screen hides but never unmounts its root; back needs no refetch', async () => {
    const back = installBackButton()
    const { dashboardSpy } = stubBaseShell()
    vi.spyOn(api, 'risk').mockResolvedValue(makeRisk())
    render(<AppShell auth={AUTH} onNotConnected={noop} />)

    fireEvent.click(tabButton('Настройки'))
    await screen.findByText('Настройки копирования')
    fireEvent.click(screen.getByRole('button', { name: /риск на сделку/i }))
    expect(isHidden(await screen.findByRole('button', { name: /сохранить/i }))).toBe(false)
    expect(isHidden(screen.getByRole('heading', { name: 'Настройки', hidden: true }))).toBe(true)
    back.press()
    expect(isHidden(await screen.findByRole('heading', { name: 'Настройки' }))).toBe(false)
    expect(dashboardSpy).toHaveBeenCalledTimes(1)
  })

  it('nested open saves the root scroll; back restores it, not the nested one', async () => {
    const back = installBackButton()
    stubBaseShell()
    vi.spyOn(api, 'risk').mockResolvedValue(makeRisk())
    render(<AppShell auth={AUTH} onNotConnected={noop} />)

    fireEvent.click(tabButton('Настройки'))
    await screen.findByText('Настройки копирования')
    const scroller = document.querySelector('.shell-content') as HTMLElement
    scroller.scrollTop = 200
    fireEvent.click(screen.getByRole('button', { name: /риск на сделку/i }))
    await screen.findByRole('button', { name: /сохранить/i })
    scroller.scrollTop = 50
    back.press()
    expect(isHidden(await screen.findByRole('heading', { name: 'Настройки' }))).toBe(false)
    expect(scroller.scrollTop).toBe(200)
  })

  it('switching tabs from under nested never writes the nested scroll into a tab slot', async () => {
    installBackButton()
    stubBaseShell(dash(), posPage())
    vi.spyOn(api, 'risk').mockResolvedValue(makeRisk())
    render(<AppShell auth={AUTH} onNotConnected={noop} />)

    fireEvent.click(tabButton('Настройки'))
    await screen.findByText('Настройки копирования')
    const scroller = document.querySelector('.shell-content') as HTMLElement
    scroller.scrollTop = 200
    fireEvent.click(screen.getByRole('button', { name: /риск на сделку/i }))
    await screen.findByRole('button', { name: /сохранить/i })
    scroller.scrollTop = 50

    fireEvent.click(tabButton('Позиции'))
    await screen.findByText('Открытые 1')
    fireEvent.click(tabButton('Настройки'))
    expect(isHidden(await screen.findByRole('heading', { name: 'Настройки' }))).toBe(false)
    expect(scroller.scrollTop).toBe(200)
  })

  it('StrictMode reaches ready with one shared dashboard, positions and activity read', async () => {
    const { dashboardSpy, positionsSpy, activitySpy } = stubBaseShell(dash(), posPage(), activityPage())
    render(<StrictMode><AppShell auth={AUTH} onNotConnected={noop} /></StrictMode>)
    await screen.findByText('Настройки копирования')
    await screen.findByText('Открыта позиция BTCUSDT')
    expect(screen.queryByLabelText('Загрузка состояния')).toBeNull()
    expect(dashboardSpy).toHaveBeenCalledTimes(1)
    expect(positionsSpy).toHaveBeenCalledTimes(1)
    expect(activitySpy).toHaveBeenCalledTimes(1)
  })

  it('reopens cached nested Risk inside TTL without another API read', async () => {
    const back = installBackButton()
    stubBaseShell()
    const riskSpy = vi.spyOn(api, 'risk').mockResolvedValue(makeRisk())
    vi.spyOn(api, 'notifications').mockResolvedValue(makeNotifications())
    render(<AppShell auth={AUTH} onNotConnected={noop} />)
    fireEvent.click(tabButton('Настройки'))
    await screen.findByText('Настройки копирования')

    fireEvent.click(screen.getByRole('button', { name: /риск на сделку/i }))
    await screen.findByRole('button', { name: /сохранить/i })
    expect(riskSpy).toHaveBeenCalledTimes(1)
    back.press()
    await screen.findByRole('heading', { name: 'Настройки' })
    fireEvent.click(screen.getByRole('button', { name: /риск на сделку/i }))
    await screen.findByRole('button', { name: /сохранить/i })
    expect(riskSpy).toHaveBeenCalledTimes(1)
  })

  it('dirty Risk prompts on Back and tab leave, while explicit discard leaves without saving', async () => {
    const back = installBackButton()
    stubBaseShell()
    vi.spyOn(api, 'risk').mockResolvedValue(makeRisk())
    const setter = vi.spyOn(api, 'setRiskPercent')

    render(<AppShell auth={AUTH} onNotConnected={noop} />)
    fireEvent.click(tabButton('Настройки'))
    await screen.findByText('Настройки копирования')
    fireEvent.click(screen.getByRole('button', { name: /риск на сделку/i }))
    await screen.findByRole('button', { name: /сохранить/i })
    fireEvent.click(screen.getByRole('radio', { name: '2,0%' }))

    back.press()
    expect(await screen.findByText('Отменить изменения?')).toBeDefined()
    back.press()
    expect(screen.queryByText('Отменить изменения?')).toBeNull()
    expect(screen.getByRole('button', { name: /сохранить 2,0%/i })).toBeDefined()
    back.press()
    expect(await screen.findByText('Отменить изменения?')).toBeDefined()
    fireEvent.click(screen.getByRole('button', { name: 'Остаться' }))
    expect(screen.queryByText('Отменить изменения?')).toBeNull()

    fireEvent.click(tabButton('Позиции'))
    expect(await screen.findByText('Отменить изменения?')).toBeDefined()
    fireEvent.click(screen.getByRole('button', { name: 'Выйти без сохранения' }))
    await screen.findByText('Нет открытых позиций')
    expect(setter).not.toHaveBeenCalled()
  })

  it('can leave during an in-flight Risk save and re-entry cannot start a second POST', async () => {
    const back = installBackButton()
    const saveGate = deferred<RiskDTO>()
    stubBaseShell()
    vi.spyOn(api, 'risk').mockResolvedValue(makeRisk())
    const setter = vi.spyOn(api, 'setRiskPercent').mockReturnValue(saveGate.promise)

    render(<AppShell auth={AUTH} onNotConnected={noop} />)
    fireEvent.click(tabButton('Настройки'))
    await screen.findByText('Настройки копирования')
    fireEvent.click(screen.getByRole('button', { name: /риск на сделку/i }))
    await screen.findByRole('button', { name: /сохранить/i })
    fireEvent.click(screen.getByRole('radio', { name: '2,0%' }))
    fireEvent.click(screen.getByRole('button', { name: /сохранить 2,0%/i }))
    expect(setter).toHaveBeenCalledTimes(1)

    back.press()
    await screen.findByRole('heading', { name: 'Настройки' })
    expect(screen.queryByText('Отменить изменения?')).toBeNull()

    fireEvent.click(screen.getByRole('button', { name: /риск на сделку/i }))
    const savingButton = await screen.findByRole('button', { name: /сохранение/i })
    expect(savingButton).toBeDisabled()
    fireEvent.click(savingButton)
    expect(setter).toHaveBeenCalledTimes(1)

    saveGate.resolve(makeRisk({ risk_percent: '0.02' }))
    await screen.findByText(/сейчас 2,0%/i)
    expect(setter).toHaveBeenCalledTimes(1)
  })

  it('can leave during an in-flight Notifications save and remount cannot duplicate it', async () => {
    const back = installBackButton()
    const saveGate = deferred<NotificationSettingsDTO>()
    stubBaseShell()
    vi.spyOn(api, 'notifications').mockResolvedValue(makeNotifications())
    const setter = vi.spyOn(api, 'setNotifications').mockReturnValue(saveGate.promise)

    render(<AppShell auth={AUTH} onNotConnected={noop} />)
    fireEvent.click(tabButton('Настройки'))
    await screen.findByText('Настройки копирования')
    fireEvent.click(screen.getByRole('button', { name: /уведомления/i }))
    fireEvent.click(await screen.findByRole('switch', { name: 'Уведомления о сделках' }))
    expect(setter).toHaveBeenCalledTimes(1)

    back.press()
    await screen.findByRole('heading', { name: 'Настройки' })
    fireEvent.click(screen.getByRole('button', { name: /уведомления/i }))
    const reopened = await screen.findByRole('switch', { name: 'Уведомления о сделках' })
    expect(reopened).toBeDisabled()
    fireEvent.click(reopened)
    expect(setter).toHaveBeenCalledTimes(1)

    saveGate.resolve(makeNotifications({ enabled: false }))
    await act(async () => {})
    expect(screen.getByRole('switch', { name: 'Уведомления о сделках' })).toHaveAttribute('aria-checked', 'false')
    expect(setter).toHaveBeenCalledTimes(1)
  })

  it('native Back closes AccountBuilder confirmation Sheet before leaving the nested screen', async () => {
    const back = installBackButton()
    stubBaseShell()
    vi.spyOn(api, 'accountBuilder').mockResolvedValue(makeAccountBuilder())
    vi.spyOn(api, 'beginConfirmation').mockResolvedValue({ token: 'disconnect-token', action: 'disconnect', account_id: 'copyc1', expires_at: null })

    render(<AppShell auth={AUTH} onNotConnected={noop} />)
    fireEvent.click(tabButton('Настройки'))
    await screen.findByText('Настройки копирования')
    fireEvent.click(screen.getByRole('button', { name: /подключение aster/i }))
    await screen.findByText('Builder подтверждён')
    fireEvent.click(screen.getByRole('button', { name: 'Отключить аккаунт' }))
    await screen.findByText('Отключить аккаунт?')

    back.press()
    expect(screen.queryByText('Отключить аккаунт?')).toBeNull()
    expect(screen.getByRole('heading', { name: 'Подключение Aster' })).toBeDefined()
    back.press()
    await screen.findByRole('heading', { name: 'Настройки' })
  })

  it('deactivates a Home confirmation Sheet when its keep-alive root is hidden', async () => {
    stubBaseShell(dash({ copy_state: 'paused' }))
    vi.spyOn(api, 'beginConfirmation').mockResolvedValue({ token: 'resume-token', action: 'resume', account_id: 'copyc1', expires_at: null })
    const resume = vi.spyOn(api, 'resume')

    render(<AppShell auth={AUTH} onNotConnected={noop} />)
    fireEvent.click(await screen.findByRole('button', { name: /возобновить/i }))
    await screen.findByText('Возобновить копирование?')
    expect(document.body.style.overflow).toBe('hidden')

    fireEvent.click(tabButton('Настройки'))
    await screen.findByText('Настройки копирования')
    await act(async () => {})
    expect(screen.queryByText('Возобновить копирование?')).toBeNull()
    expect(document.body.style.overflow).toBe('')

    fireEvent.click(tabButton('Главная'))
    await screen.findByRole('button', { name: /возобновить/i })
    expect(screen.queryByText('Возобновить копирование?')).toBeNull()
    expect(resume).not.toHaveBeenCalled()
  })

  async function openResumeSheet(resume_context: ResumeContextDTO | null) {
    stubBaseShell(dash({ copy_state: 'paused' }))
    vi.spyOn(api, 'beginConfirmation').mockResolvedValue({ token: 'resume-context', action: 'resume', account_id: 'copyc1', expires_at: null, resume_context })
    render(<AppShell auth={AUTH} onNotConnected={noop} />)
    fireEvent.click(await screen.findByRole('button', { name: /возобновить/i }))
    await screen.findByText('Возобновить копирование?')
  }

  it('resume Sheet explains the proven flat context instead of claiming a position', async () => {
    await openResumeSheet({ snapshot_freshness: 'fresh', master_in_position: false, permission_ok: true })
    expect(screen.getByText(RESUME_CONFIRM_FLAT_BODY)).toBeDefined()
    expect(screen.queryByText(RESUME_CONFIRM_BODY)).toBeNull()
  })

  it('resume Sheet claims a position only for a fresh exposed master', async () => {
    await openResumeSheet({ snapshot_freshness: 'fresh', master_in_position: true, permission_ok: true })
    expect(screen.getByText(RESUME_CONFIRM_BODY)).toBeDefined()
    expect(screen.queryByText(RESUME_CONFIRM_FLAT_BODY)).toBeNull()
  })

  it('resume Sheet stays neutral for stale or unknown context', async () => {
    await openResumeSheet({ snapshot_freshness: 'stale', master_in_position: false, permission_ok: null })
    expect(screen.queryByText(RESUME_CONFIRM_FLAT_BODY)).toBeNull()
    expect(screen.queryByText(RESUME_CONFIRM_BODY)).toBeNull()
    expect(document.querySelector('.lede')?.textContent).toContain('После проверки актуального состояния')
  })

  it('50 Settings → Risk → Back cycles keep DOM and API ownership bounded', async () => {
    const back = installBackButton()
    const resources = new MiniAppResources(AUTH, 'lifecycle-50')
    const { dashboardSpy, positionsSpy, activitySpy } = stubBaseShell()
    const riskSpy = vi.spyOn(api, 'risk').mockResolvedValue(makeRisk())
    const notifSpy = vi.spyOn(api, 'notifications').mockResolvedValue(makeNotifications())
    const statusSpy = vi.spyOn(api, 'status').mockResolvedValue({} as never)
    const accountSpy = vi.spyOn(api, 'accountBuilder').mockResolvedValue({} as never)

    render(<AppShell auth={AUTH} resources={resources} onNotConnected={noop} />)
    fireEvent.click(tabButton('Настройки'))
    await screen.findByText('Настройки копирования')
    await act(async () => {})
    await act(async () => {})

    fireEvent.click(screen.getByRole('button', { name: /риск на сделку/i }))
    await screen.findByRole('button', { name: /сохранить/i })
    back.press()
    await screen.findByRole('heading', { name: 'Настройки' })

    const baselineNodes = document.querySelectorAll('*').length
    const counts = () => [dashboardSpy, positionsSpy, activitySpy, riskSpy, notifSpy, statusSpy, accountSpy].map((s) => s.mock.calls.length)
    const before = counts()
    for (let i = 0; i < 50; i += 1) {
      fireEvent.click(screen.getByRole('button', { name: /риск на сделку/i }))
      expect(screen.getByRole('button', { name: /сохранить/i })).toBeDefined()
      back.press()
      expect(screen.getByRole('heading', { name: 'Настройки' })).toBeDefined()
    }
    expect(counts()).toEqual(before)
    expect(document.querySelectorAll('*').length).toBe(baselineNodes)
    expect(document.body.style.overflow).toBe('')
    for (const key of ['dashboard', 'positions', 'risk', 'notifications', 'status', 'accountBuilder'] as const) {
      expect(resources.getSnapshot(key).inflight).toBe(false)
    }
  }, 15_000)
})

describe('HomeScreen loading lifecycle', () => {
  it('keeps pause locked across remount until an ambiguous timeout is authoritatively reconciled', async () => {
    const resources = new MiniAppResources(AUTH, 'home-pause-ambiguous')
    resources.publishConfirmed('dashboard', dash({ copy_state: 'active' }))
    resources.publishConfirmed('positions', emptyPos())
    const reconcile = deferred<DashboardDTO>()
    const dashboardSpy = vi.spyOn(api, 'dashboard').mockReturnValue(reconcile.promise)
    const pauseSpy = vi.spyOn(api, 'pause').mockRejectedValue(new ApiError(0, 'timeout_error', 'response lost'))

    const first = render(<HomeScreen auth={AUTH} resources={resources} onNotConnected={noop} />)
    fireEvent.click(screen.getByRole('button', { name: /поставить на паузу/i }))
    await waitFor(() => expect(dashboardSpy).toHaveBeenCalledTimes(1))
    expect(pauseSpy).toHaveBeenCalledTimes(1)
    expect(resources.mutationLocked('pause-resume')).toBe(true)

    first.unmount()
    render(<HomeScreen auth={AUTH} resources={resources} onNotConnected={noop} />)
    const reopened = screen.getByRole('button', { name: /поставить на паузу/i })
    expect(reopened).toBeDisabled()
    fireEvent.click(reopened)
    expect(pauseSpy).toHaveBeenCalledTimes(1)

    reconcile.resolve(dash({ copy_state: 'paused' }))
    await screen.findByRole('button', { name: /возобновить/i })
    await waitFor(() => expect(resources.mutationLocked('pause-resume')).toBe(false))
    expect(pauseSpy).toHaveBeenCalledTimes(1)
  })

  it('ambiguous pause never treats a pre-mutation strong Dashboard flight as reconciliation', async () => {
    const resources = new MiniAppResources(AUTH, 'home-pause-causal-fence')
    resources.publishConfirmed('dashboard', dash({ copy_state: 'active' }))
    resources.publishConfirmed('positions', emptyPos())
    const oldGate = deferred<DashboardDTO>()
    const currentGate = deferred<DashboardDTO>()
    const dashboardSpy = vi.spyOn(api, 'dashboard').mockReturnValueOnce(oldGate.promise).mockReturnValueOnce(currentGate.promise)
    const pauseSpy = vi.spyOn(api, 'pause').mockRejectedValue(new ApiError(0, 'timeout_error', 'response lost'))

    const oldRead = resources.refresh('dashboard', 'strong')
    render(<HomeScreen auth={AUTH} resources={resources} onNotConnected={noop} />)
    fireEvent.click(screen.getByRole('button', { name: /поставить на паузу/i }))
    await waitFor(() => expect(pauseSpy).toHaveBeenCalledTimes(1))

    oldGate.resolve(dash({ copy_state: 'active' }))
    await oldRead
    await waitFor(() => expect(dashboardSpy).toHaveBeenCalledTimes(2))
    expect(resources.mutationState('pause-resume')).toBe('active')
    expect(screen.getByRole('button', { name: /пауз/i })).toBeDisabled()

    currentGate.resolve(dash({ copy_state: 'paused' }))
    await screen.findByRole('button', { name: /возобновить/i })
    await waitFor(() => expect(resources.mutationState('pause-resume')).toBeNull())
    expect(pauseSpy).toHaveBeenCalledTimes(1)
  })

  it('keeps pause fail-closed across remount, then a later strong read unlocks exactly one fresh user retry', async () => {
    const resources = new MiniAppResources(AUTH, 'home-pause-double-unknown')
    const onMutated = vi.fn()
    resources.publishConfirmed('dashboard', dash({ copy_state: 'active' }))
    resources.publishConfirmed('positions', emptyPos())
    const dashboardSpy = vi.spyOn(api, 'dashboard')
      .mockRejectedValueOnce(new ApiError(0, 'network_error', 'verify lost'))
      .mockResolvedValue(dash({ copy_state: 'active' }))
    const pauseSpy = vi.spyOn(api, 'pause')
      .mockRejectedValueOnce(new ApiError(0, 'timeout_error', 'response lost'))
      .mockResolvedValueOnce(dash({ copy_state: 'paused' }))

    const first = render(<HomeScreen auth={AUTH} resources={resources} onNotConnected={noop} onMutated={onMutated} />)
    fireEvent.click(screen.getByRole('button', { name: /поставить на паузу/i }))
    await waitFor(() => expect(dashboardSpy).toHaveBeenCalledTimes(1))
    await waitFor(() => expect(resources.mutationLocked('pause-resume')).toBe(true))
    expect(pauseSpy).toHaveBeenCalledTimes(1)

    first.unmount()
    render(<HomeScreen auth={AUTH} resources={resources} onNotConnected={noop} onMutated={onMutated} />)
    const reopened = screen.getByRole('button', { name: /поставить на паузу/i })
    expect(reopened).toBeDisabled()
    fireEvent.click(reopened)
    expect(pauseSpy).toHaveBeenCalledTimes(1)
    expect(resources.mutationState('pause-resume')).toBe('unknown')

    expect(screen.queryByRole('button', { name: 'Обновить данные' })).toBeNull()
    await waitFor(() => expect(resources.mutationState('pause-resume')).toBeNull(), { timeout: 3000 })
    expect(dashboardSpy.mock.calls.length).toBeGreaterThanOrEqual(2)
    expect(pauseSpy).toHaveBeenCalledTimes(1)
    await waitFor(() => expect(onMutated).toHaveBeenCalledTimes(1))
    const retry = screen.getByRole('button', { name: /поставить на паузу/i })
    expect(retry).toBeEnabled()
    fireEvent.click(retry)
    fireEvent.click(retry)
    await screen.findByRole('button', { name: /возобновить/i })
    expect(pauseSpy).toHaveBeenCalledTimes(2)
  })

  it('treats a pending refresh as normal and only an outage as transport-stale', () => {
    const resources = new MiniAppResources(AUTH, 'root-stale-honesty')
    resources.publishConfirmed('dashboard', dash({ system_state: 'ready' }))
    resources.publishConfirmed('positions', emptyPos())
    resources.invalidate(['dashboard', 'positions'])
    vi.spyOn(api, 'dashboard').mockReturnValue(new Promise(() => {}))
    vi.spyOn(api, 'positions').mockReturnValue(new Promise(() => {}))
    const live = { health: 'live' as 'live' | 'reconnecting' | 'connecting' | 'stale', revision: 1, lastUpdatedAt: Date.now(), retrying: false }
    vi.spyOn(resources, 'getLiveSnapshot').mockImplementation(() => live)

    const home = render(<HomeScreen auth={AUTH} resources={resources} onNotConnected={noop} active />)
    expect(screen.queryByText(/данные требуют проверки/i)).toBeNull()
    home.unmount()
    const positions = render(<PositionsScreen auth={AUTH} resources={resources} active warm />)
    expect(screen.queryByText(/снимок позиций устарел/i)).toBeNull()
    positions.unmount()

    live.health = 'stale'
    render(<AppShell auth={AUTH} resources={resources} onNotConnected={noop} />)
    expect(screen.getByText(/нет связи/i)).toBeDefined()
    expect(screen.queryByText(/данные требуют проверки/i)).toBeNull()
  })

  it('reconciles an ambiguous resume timeout from authoritative Dashboard without replaying resume', async () => {
    const resources = new MiniAppResources(AUTH, 'home-resume-ambiguous')
    resources.publishConfirmed('dashboard', dash({ copy_state: 'paused' }))
    resources.publishConfirmed('positions', emptyPos())
    vi.spyOn(api, 'beginConfirmation').mockResolvedValue({ token: 'resume-ambiguous', action: 'resume', account_id: 'copyc1', expires_at: null })
    const resumeSpy = vi.spyOn(api, 'resume').mockRejectedValue(new ApiError(0, 'network_error', 'response lost'))
    const dashboardSpy = vi.spyOn(api, 'dashboard').mockResolvedValue(dash({ copy_state: 'active' }))

    render(<HomeScreen auth={AUTH} resources={resources} onNotConnected={noop} />)
    fireEvent.click(screen.getByRole('button', { name: /возобновить/i }))
    await screen.findByText('Возобновить копирование?')
    fireEvent.click(screen.getByRole('button', { name: 'Подтвердить возобновление' }))
    await screen.findByRole('button', { name: /поставить на паузу/i })
    expect(resumeSpy).toHaveBeenCalledTimes(1)
    expect(dashboardSpy).toHaveBeenCalledTimes(1)
    expect(resources.mutationLocked('pause-resume')).toBe(false)
  })

  it('ambiguous resume fences a pre-mutation strong Dashboard flight before recovery', async () => {
    const resources = new MiniAppResources(AUTH, 'home-resume-causal-fence')
    resources.publishConfirmed('dashboard', dash({ copy_state: 'paused' }))
    resources.publishConfirmed('positions', emptyPos())
    const oldGate = deferred<DashboardDTO>()
    const currentGate = deferred<DashboardDTO>()
    const dashboardSpy = vi.spyOn(api, 'dashboard').mockReturnValueOnce(oldGate.promise).mockReturnValueOnce(currentGate.promise)
    vi.spyOn(api, 'beginConfirmation').mockResolvedValue({ token: 'resume-causal-fence', action: 'resume', account_id: 'copyc1', expires_at: null })
    const resumeSpy = vi.spyOn(api, 'resume').mockRejectedValue(new ApiError(0, 'network_error', 'response lost'))

    const oldRead = resources.refresh('dashboard', 'strong')
    render(<HomeScreen auth={AUTH} resources={resources} onNotConnected={noop} />)
    fireEvent.click(screen.getByRole('button', { name: /возобновить/i }))
    await screen.findByText('Возобновить копирование?')
    fireEvent.click(screen.getByRole('button', { name: 'Подтвердить возобновление' }))
    await waitFor(() => expect(resumeSpy).toHaveBeenCalledTimes(1))

    oldGate.resolve(dash({ copy_state: 'paused' }))
    await oldRead
    await waitFor(() => expect(dashboardSpy).toHaveBeenCalledTimes(2))
    expect(resources.mutationState('pause-resume')).toBe('active')

    currentGate.resolve(dash({ copy_state: 'active' }))
    await screen.findByRole('button', { name: /поставить на паузу/i })
    await waitFor(() => expect(resources.mutationState('pause-resume')).toBeNull())
    expect(resumeSpy).toHaveBeenCalledTimes(1)
  })

  it('a late first response never overwrites a newer one', async () => {
    const oldPage = deferred<DashboardDTO>()
    const newPage = deferred<DashboardDTO>()
    const dashboardSpy = vi.spyOn(api, 'dashboard').mockReturnValueOnce(oldPage.promise).mockReturnValueOnce(newPage.promise)
    vi.spyOn(api, 'positions').mockResolvedValue(emptyPos())

    const { rerender } = render(<HomeScreen auth={{ initData: 'first' }} onNotConnected={noop} />)
    rerender(<HomeScreen auth={{ initData: 'second' }} onNotConnected={noop} />)
    newPage.resolve(dash({ open_positions: 7 }))
    await screen.findByText('7')
    oldPage.resolve(dash({ open_positions: 2 }))
    await act(async () => {})
    expect(screen.getByText('7')).toBeDefined()
    expect(screen.queryByText('2')).toBeNull()
    expect(dashboardSpy).toHaveBeenCalledTimes(2)
  })

  it('paints the dashboard before the positions read resolves', async () => {
    const dashboardGate = deferred<DashboardDTO>()
    const positionsGate = deferred<PositionPageDTO>()
    const dashboardSpy = vi.spyOn(api, 'dashboard').mockReturnValue(dashboardGate.promise)
    const positionsSpy = vi.spyOn(api, 'positions').mockReturnValue(positionsGate.promise)
    render(<HomeScreen auth={AUTH} onNotConnected={noop} />)

    expect(screen.getByLabelText('Загрузка состояния')).toBeDefined()
    dashboardGate.resolve(dash())
    await screen.findByRole('heading', { name: 'PnL открытых позиций' })
    expect(screen.queryByLabelText('Загрузка состояния')).toBeNull()
    expect(positionsSpy).not.toHaveBeenCalled()

    positionsGate.resolve(posPage())
    expect(screen.queryByText('Активная позиция')).toBeNull()
    await act(async () => {})
    expect(dashboardSpy).toHaveBeenCalledTimes(1)
    expect(positionsSpy).not.toHaveBeenCalled()
  })

  it('warm activation refetches only when the snapshot aged out', async () => {
    const loadedAt = Date.now()
    const dashboardSpy = vi.spyOn(api, 'dashboard')
      .mockResolvedValueOnce(dash({ open_positions: 2 }))
      .mockResolvedValue(dash({ open_positions: 5 }))
    vi.spyOn(api, 'positions').mockResolvedValue(emptyPos())

    const { rerender } = render(<HomeScreen auth={AUTH} onNotConnected={noop} active={false} />)
    await screen.findByRole('heading', { name: 'PnL открытых позиций' })
    expect(dashboardSpy).toHaveBeenCalledTimes(1)

    rerender(<HomeScreen auth={AUTH} onNotConnected={noop} active />)
    await screen.findByRole('heading', { name: 'PnL открытых позиций' })
    expect(dashboardSpy).toHaveBeenCalledTimes(1)

    rerender(<HomeScreen auth={AUTH} onNotConnected={noop} active={false} />)
    const nowSpy = vi.spyOn(Date, 'now').mockReturnValue(loadedAt + HOME_REVALIDATE_MS + 5_000)
    rerender(<HomeScreen auth={AUTH} onNotConnected={noop} active />)
    nowSpy.mockRestore()
    await screen.findByText('5')
    expect(dashboardSpy).toHaveBeenCalledTimes(2)
    expect(dashboardSpy.mock.lastCall?.slice(0, 2)).toEqual([AUTH, true])
  })

  it('a strong Dashboard response covers its own matching REST live publication', async () => {
    const resources = new MiniAppResources(AUTH, 'home-live-self-fence')
    const live = { health: 'connecting' as 'live' | 'reconnecting' | 'connecting' | 'stale', revision: 1, lastUpdatedAt: 0, retrying: false }
    vi.spyOn(resources, 'getLiveSnapshot').mockImplementation(() => live)
    const strongGate = deferred<DashboardDTO>()
    const dashboardSpy = vi.spyOn(api, 'dashboard').mockReturnValue(strongGate.promise)
    const capturedAt = '2026-09-10T06:02:48.123456+00:00'

    render(<HomeScreen auth={AUTH} resources={resources} onNotConnected={noop} />)
    await waitFor(() => expect(dashboardSpy).toHaveBeenCalledTimes(1))
    expect(dashboardSpy.mock.calls[0]?.slice(0, 2)).toEqual([AUTH, true])

    live.health = 'live'; live.revision = 2; live.lastUpdatedAt = Date.now()
    act(() => applyLiveUpdate(resources, { resources: ['dashboard', 'positions', 'status'], revision: 2, source: 'rest', capturedAt }))
    strongGate.resolve(dash({ open_positions: 3, snapshot_captured_at: capturedAt }))

    await screen.findByText('3')
    await act(async () => {})
    await act(async () => {})
    expect(resources.getSnapshot('dashboard').stale).toBe(false)
    expect(resources.getSnapshot('dashboard').strength).toBe('strong')
    expect(dashboardSpy).toHaveBeenCalledTimes(1)
  })

  it('a newer mark live boundary still fences the strong response and converges with one weak cache read', async () => {
    const resources = new MiniAppResources(AUTH, 'home-live-mark-overtake')
    const live = { health: 'connecting' as 'live' | 'reconnecting' | 'connecting' | 'stale', revision: 1, lastUpdatedAt: 0, retrying: false }
    vi.spyOn(resources, 'getLiveSnapshot').mockImplementation(() => live)
    const strongGate = deferred<DashboardDTO>()
    const weakGate = deferred<DashboardDTO>()
    const dashboardSpy = vi.spyOn(api, 'dashboard').mockReturnValueOnce(strongGate.promise).mockReturnValueOnce(weakGate.promise)
    const capturedAt = '2026-09-10T06:02:48.123456+00:00'

    render(<HomeScreen auth={AUTH} resources={resources} onNotConnected={noop} />)
    await waitFor(() => expect(dashboardSpy).toHaveBeenCalledTimes(1))
    live.health = 'live'; live.revision = 3; live.lastUpdatedAt = Date.now()
    act(() => {
      applyLiveUpdate(resources, { resources: ['dashboard', 'positions', 'status'], revision: 2, source: 'rest', capturedAt })
      applyLiveUpdate(resources, { resources: ['dashboard', 'positions'], revision: 3, source: 'mark-price', capturedAt })
    })
    strongGate.resolve(dash({ open_positions: 1, snapshot_captured_at: capturedAt }))

    await waitFor(() => expect(dashboardSpy).toHaveBeenCalledTimes(2))
    expect(dashboardSpy.mock.calls.map((c) => c[1])).toEqual([true, false])
    expect(resources.getSnapshot('dashboard').stale).toBe(true)
    weakGate.resolve(dash({ open_positions: 4, snapshot_captured_at: capturedAt }))
    await screen.findByText('4')
    await act(async () => {})
    expect(resources.getSnapshot('dashboard').stale).toBe(false)
    expect(dashboardSpy).toHaveBeenCalledTimes(2)
  })

  it('weak reads cannot resolve retained pause uncertainty, while HomeScreen forces strong resolution even on live WS (P0-FE-LOCK)', async () => {
    const resources = new MiniAppResources(AUTH, 'home-live-unknown-recovery')
    resources.publishConfirmed('dashboard', dash({ copy_state: 'active' }))
    const release = resources.acquireMutation('pause-resume')
    expect(resources.markMutationUnknown('pause-resume', 'pause')).toBe(true)
    release?.()
    vi.spyOn(resources, 'getLiveSnapshot').mockReturnValue({ health: 'live', revision: 5, lastUpdatedAt: Date.now(), retrying: false })
    const dashboardSpy = vi.spyOn(api, 'dashboard').mockResolvedValue(dash({ copy_state: 'active' }))

    resources.invalidate(['dashboard'])
    await resources.refresh('dashboard', 'weak')
    expect(dashboardSpy.mock.calls[0]?.slice(0, 2)).toEqual([AUTH, false])
    expect(resources.mutationState('pause-resume')).toBe('unknown')

    render(<HomeScreen auth={AUTH} resources={resources} onNotConnected={noop} />)
    await waitFor(() => expect(dashboardSpy).toHaveBeenCalledTimes(2))
    expect(dashboardSpy.mock.calls[1]?.slice(0, 2)).toEqual([AUTH, true])
    await waitFor(() => expect(resources.mutationState('pause-resume')).toBeNull())
  })

  it('cold-start mark-price ticks stay weak while live health is reconnecting (DEF-3D-01)', async () => {
    const resources = new MiniAppResources(AUTH, 'home-cold-start-mark-ticks')
    const live = { health: 'reconnecting' as const, revision: 0, lastUpdatedAt: 0, retrying: true }
    vi.spyOn(resources, 'getLiveSnapshot').mockImplementation(() => live)
    const dashboardSpy = vi.spyOn(api, 'dashboard').mockImplementation(async () =>
      dash({ open_positions: 1, snapshot_captured_at: '2026-09-10T06:02:48.000000+00:00' }),
    )

    render(<HomeScreen auth={AUTH} resources={resources} onNotConnected={noop} />)
    await waitFor(() => expect(dashboardSpy).toHaveBeenCalledTimes(1))
    expect(dashboardSpy.mock.calls[0]?.slice(0, 2)).toEqual([AUTH, true])
    expect(resources.getSnapshot('dashboard').strength).toBe('strong')

    for (const rev of [1, 2, 3]) {
      act(() => applyLiveUpdate(resources, { resources: ['dashboard', 'positions'], revision: rev, source: 'mark-price', capturedAt: '2026-09-10T06:02:48.000000+00:00' }))
      await waitFor(() => expect(dashboardSpy).toHaveBeenCalledTimes(1 + rev))
    }
    expect(dashboardSpy.mock.calls.map((c) => c[1])).toEqual([true, false, false, false])
    expect(resources.getSnapshot('dashboard').strength).toBe('strong')

    act(() => resources.invalidate(['dashboard']))
    await waitFor(() => expect(dashboardSpy).toHaveBeenCalledTimes(5))
    expect(dashboardSpy.mock.calls[4]?.slice(0, 2)).toEqual([AUTH, true])
  })
})

describe('Part 2A: shell warmup and activation revalidation', () => {
  const mountAppSession = () => {
    installTelegramSession('test-init', { setHeaderColor: vi.fn(), setBackgroundColor: vi.fn() })
    return vi.spyOn(api, 'session').mockResolvedValue(connectedSession())
  }

  it('full startup budget is four reads total: session + shared dashboard + positions + activity', async () => {
    const sessionSpy = mountAppSession()
    const { dashboardSpy, positionsSpy, activitySpy } = stubBaseShell(dash(), posPage(), activityPage())
    render(<App />)
    await screen.findByText('Настройки копирования')
    await screen.findByText('Открыта позиция BTCUSDT')
    expect([sessionSpy, dashboardSpy, positionsSpy, activitySpy].map((s) => s.mock.calls.length)).toEqual([1, 1, 1, 1])
  })

  it('a resource-level invalid session disposes the connected scope and returns App to the gate', async () => {
    mountAppSession()
    const dashboardSpy = vi.spyOn(api, 'dashboard').mockRejectedValue(new ApiError(401, 'invalid_session', 'expired'))
    const positionsSpy = vi.spyOn(api, 'positions')
    const activitySpy = vi.spyOn(api, 'activityFeed')
    render(<App />)
    await screen.findByRole('heading', { name: 'Откройте из бота' })
    expect(dashboardSpy).toHaveBeenCalledTimes(1)
    expect(positionsSpy).not.toHaveBeenCalled()
    expect(activitySpy).not.toHaveBeenCalled()
  })

  it('a direct Home mutation 401 uses the same hard scope teardown and returns App to the gate', async () => {
    mountAppSession()
    stubBaseShell(dash({ copy_state: 'active' }))
    const pauseSpy = vi.spyOn(api, 'pause').mockRejectedValue(new ApiError(401, 'invalid_session', 'expired'))
    render(<App />)
    fireEvent.click(await screen.findByRole('button', { name: /поставить на паузу/i }))
    await screen.findByRole('heading', { name: 'Откройте из бота' })
    expect(pauseSpy).toHaveBeenCalledTimes(1)
  })

  it('warmup waits until Home reaches ready', async () => {
    const dashboardGate = deferred<DashboardDTO>()
    const positionsGate = deferred<PositionPageDTO>()
    const dashboardSpy = vi.spyOn(api, 'dashboard').mockReturnValue(dashboardGate.promise)
    const positionsSpy = vi.spyOn(api, 'positions').mockReturnValue(positionsGate.promise)
    const activitySpy = vi.spyOn(api, 'activityFeed').mockResolvedValue(emptyActivity())
    render(<AppShell auth={AUTH} onNotConnected={noop} />)

    await act(async () => {})
    expect(dashboardSpy).toHaveBeenCalledTimes(1)
    expect(positionsSpy).toHaveBeenCalledTimes(0)
    expect(activitySpy).toHaveBeenCalledTimes(0)

    dashboardGate.resolve(dash())
    await screen.findByRole('heading', { name: 'PnL открытых позиций' })
    positionsGate.resolve(emptyPos())
    await screen.findByText('Настройки копирования')
    expect([dashboardSpy, positionsSpy, activitySpy].map((s) => s.mock.calls.length)).toEqual([1, 1, 1])
  })

  it('an early Positions tap gets exactly one correctness follow-up after Home strong refresh', async () => {
    const dashboardGate = deferred<DashboardDTO>()
    vi.spyOn(api, 'dashboard').mockReturnValue(dashboardGate.promise)
    const positionsSpy = vi.spyOn(api, 'positions')
      .mockResolvedValueOnce(emptyPos())
      .mockResolvedValueOnce(posPage({ positions: [makePosition({ symbol: 'ETHUSDT' })], count: 1 }))
    vi.spyOn(api, 'activityFeed').mockResolvedValue(emptyActivity())
    render(<AppShell auth={AUTH} onNotConnected={noop} />)

    fireEvent.click(tabButton('Позиции'))
    await screen.findByText('Нет открытых позиций')
    expect(positionsSpy).toHaveBeenCalledTimes(1)

    dashboardGate.resolve(dash())
    await screen.findByText('Настройки копирования')
    await screen.findByText('Открытые 1')
    expect(screen.getAllByText(/ETHUSDT/)).toHaveLength(1)
    expect(positionsSpy).toHaveBeenCalledTimes(2)
    expect(positionsSpy.mock.lastCall?.slice(0, 2)).toEqual([AUTH, false])
    await act(async () => {})
    expect(positionsSpy).toHaveBeenCalledTimes(2)
  })

  it('positions activation refetches exactly once past TTL, never within', async () => {
    const t0 = Date.now()
    const positionsSpy = vi.spyOn(api, 'positions').mockResolvedValue(emptyPos())
    const { rerender } = render(<PositionsScreen auth={AUTH} />)
    await screen.findByText('Нет открытых позиций')
    expect(positionsSpy).toHaveBeenCalledTimes(1)

    rerender(<PositionsScreen auth={AUTH} active={false} />)
    rerender(<PositionsScreen auth={AUTH} active />)
    await screen.findByText('Нет открытых позиций')
    expect(positionsSpy).toHaveBeenCalledTimes(1)

    rerender(<PositionsScreen auth={AUTH} active={false} />)
    const nowSpy = vi.spyOn(Date, 'now').mockReturnValue(t0 + HOME_REVALIDATE_MS + 5_000)
    rerender(<PositionsScreen auth={AUTH} active />)
    nowSpy.mockRestore()
    await screen.findByText('Нет открытых позиций')
    expect(positionsSpy).toHaveBeenCalledTimes(2)
    expect(positionsSpy.mock.lastCall?.slice(0, 2)).toEqual([AUTH, false])
  })

  it('a live history invalidation leaves the hidden keep-alive tab alone', async () => {
    const { activitySpy } = stubBaseShell()
    const resources = new MiniAppResources(AUTH, 'shell-hidden-history-live')
    render(<AppShell auth={AUTH} resources={resources} onNotConnected={noop} />)
    await screen.findByText('Событий пока нет')
    expect(activitySpy).toHaveBeenCalledTimes(1)

    act(() => resources.history.liveInvalidate())
    await act(async () => {})
    expect(activitySpy).toHaveBeenCalledTimes(1)

    fireEvent.click(tabButton('Активность'))
    await act(async () => {})
    await screen.findByText('Событий пока нет')
    expect(activitySpy).toHaveBeenCalledTimes(2)
  })

  it('widens the history self-heal delay while failures repeat', async () => {
    vi.useFakeTimers()
    try {
      const activitySpy = vi.spyOn(api, 'activityFeed').mockRejectedValue(new ApiError(0, 'network_error', 'down'))
      render(<ActivityScreen auth={AUTH} />)
      await act(async () => {})
      expect(activitySpy).toHaveBeenCalledTimes(1)
      await act(async () => { await vi.advanceTimersByTimeAsync(1_000) })
      expect(activitySpy).toHaveBeenCalledTimes(2)
      await act(async () => { await vi.advanceTimersByTimeAsync(1_000) })
      expect(activitySpy).toHaveBeenCalledTimes(2)
      await act(async () => { await vi.advanceTimersByTimeAsync(1_000) })
      expect(activitySpy).toHaveBeenCalledTimes(3)
    } finally {
      vi.useRealTimers()
    }
  })

  it('activity keeps its 60 s floor: 35 s is free, 65 s refetches once', async () => {
    const t0 = Date.now()
    const activitySpy = vi.spyOn(api, 'activityFeed').mockResolvedValue(emptyActivity())
    const { rerender } = render(<ActivityScreen auth={AUTH} />)
    await screen.findByText('Событий пока нет')
    expect(activitySpy).toHaveBeenCalledTimes(1)

    for (const [age, expected] of [[35_000, 1], [65_000, 2]] as const) {
      rerender(<ActivityScreen auth={AUTH} active={false} />)
      const nowSpy = vi.spyOn(Date, 'now').mockReturnValue(t0 + age)
      rerender(<ActivityScreen auth={AUTH} active />)
      nowSpy.mockRestore()
      await screen.findByText('Событий пока нет')
      expect(activitySpy).toHaveBeenCalledTimes(expected)
    }
  })

  it('Activity ignores foreground while hidden, then TTL-refreshes on activation and active foreground', async () => {
    const t0 = 1_800_000_000_000
    const now = vi.spyOn(Date, 'now').mockReturnValue(t0)
    const { activitySpy } = stubBaseShell()
    render(<AppShell auth={AUTH} onNotConnected={noop} />)
    await screen.findByText('Событий пока нет')
    expect(activitySpy).toHaveBeenCalledTimes(1)

    now.mockReturnValue(t0 + ACTIVITY_REVALIDATE_MS + 5_000)
    act(() => window.dispatchEvent(new Event('focus')))
    await act(async () => {})
    expect(activitySpy).toHaveBeenCalledTimes(1)

    fireEvent.click(tabButton('Активность'))
    await act(async () => {})
    expect(activitySpy).toHaveBeenCalledTimes(2)

    now.mockReturnValue(t0 + (ACTIVITY_REVALIDATE_MS + 5_000) * 2)
    act(() => window.dispatchEvent(new Event('focus')))
    await act(async () => {})
    expect(activitySpy).toHaveBeenCalledTimes(3)
    now.mockRestore()
  })

  it('revalidation past TTL never resets appended pagination', async () => {
    const t0 = Date.now()
    const activitySpy = vi.spyOn(api, 'activityFeed')
      .mockResolvedValueOnce(activityPage({ items: [activityItem()], has_next: true }))
      .mockResolvedValueOnce(activityPage({ items: [activityItem({ title: 'Сделка B открыта' })], has_next: false }))
      .mockResolvedValue({ ...activityPage(), latest_seq: 11 })
    const { rerender } = render(<ActivityScreen auth={AUTH} />)
    await screen.findByText('Открыта позиция BTCUSDT')

    fireEvent.click(screen.getByRole('button', { name: 'Показать ещё' }))
    await screen.findByText('Сделка B открыта')
    rerender(<ActivityScreen auth={AUTH} active={false} />)
    const nowSpy = vi.spyOn(Date, 'now').mockReturnValue(t0 + 65_001)
    rerender(<ActivityScreen auth={AUTH} active />)
    nowSpy.mockRestore()
    await screen.findByText('Сделка B открыта')
    expect(screen.getByText('Открыта позиция BTCUSDT')).toBeDefined()
    expect(screen.queryByText('Есть новые события')).toBeNull()
    expect(activitySpy).toHaveBeenCalledTimes(3)
  })

  it('activation never fires while the first fetch is still in flight', async () => {
    const gate = deferred<PositionPageDTO>()
    const positionsSpy = vi.spyOn(api, 'positions').mockReturnValue(gate.promise)
    const { rerender } = render(<PositionsScreen auth={AUTH} active />)
    expect(screen.getByLabelText('Загрузка позиций')).toBeDefined()
    rerender(<PositionsScreen auth={AUTH} active={false} />)
    rerender(<PositionsScreen auth={AUTH} active />)
    await act(async () => {})
    expect(positionsSpy).toHaveBeenCalledTimes(1)
    gate.resolve(emptyPos())
    await screen.findByText('Нет открытых позиций')
    expect(positionsSpy).toHaveBeenCalledTimes(1)
  })

  it('failed warmup shows the honest error UI without a button, activation past TTL retries', async () => {
    const positionsSpy = vi.spyOn(api, 'positions')
      .mockRejectedValueOnce(new ApiError(500, 'network_error', 'down'))
      .mockResolvedValue(emptyPos())
    const { rerender } = render(<PositionsScreen auth={AUTH} active={false} warm={false} />)
    expect(screen.getByLabelText('Загрузка позиций')).toBeDefined()
    expect(positionsSpy).toHaveBeenCalledTimes(0)

    rerender(<PositionsScreen auth={AUTH} active={false} warm />)
    await screen.findByText('Нет связи')
    expect(screen.queryByRole('button', { name: /повторить/i })).toBeNull()
    expect(positionsSpy).toHaveBeenCalledTimes(1)

    const nowSpy = vi.spyOn(Date, 'now').mockReturnValue(Date.now() + HOME_REVALIDATE_MS + 5_000)
    rerender(<PositionsScreen auth={AUTH} active warm />)
    nowSpy.mockRestore()
    await screen.findByText('Нет открытых позиций')
    expect(positionsSpy).toHaveBeenCalledTimes(2)
  })
})

describe('Corrective: mutation-driven invalidation', () => {
  it('Risk save shares Dashboard immediately, then Settings performs only its required stale follow-up', async () => {
    const back = installBackButton()
    const bgGate = deferred<DashboardDTO>()
    const dashboardSpy = vi.spyOn(api, 'dashboard')
      .mockResolvedValueOnce(dash({ risk_percent: '0.01' }))
      .mockReturnValue(bgGate.promise)
    vi.spyOn(api, 'positions').mockResolvedValue(emptyPos())
    vi.spyOn(api, 'activityFeed').mockResolvedValue(emptyActivity())
    vi.spyOn(api, 'risk').mockResolvedValue(makeRisk())
    const setter = vi.spyOn(api, 'setRiskPercent').mockResolvedValue(makeRisk({ risk_percent: '0.02' }))
    render(<AppShell auth={AUTH} onNotConnected={noop} />)

    fireEvent.click(tabButton('Настройки'))
    await screen.findByText('Настройки копирования')
    expect(screen.getByRole('button', { name: /риск на сделку.*1%/i })).toBeDefined()

    fireEvent.click(screen.getByRole('button', { name: /риск на сделку/i }))
    await screen.findByRole('button', { name: /сохранить/i })
    fireEvent.click(screen.getByRole('radio', { name: '2,0%' }))
    fireEvent.click(screen.getByRole('button', { name: /сохранить 2,0%/i }))
    await screen.findByText(/сохранено · 2,0%/i)
    expect(setter).toHaveBeenCalledTimes(1)

    back.press()
    expect(isHidden(await screen.findByRole('heading', { name: 'Настройки' }))).toBe(false)
    await act(async () => {})
    expect(screen.queryByLabelText('Загрузка настроек')).toBeNull()
    expect(dashboardSpy).toHaveBeenCalledTimes(2)
    expect(dashboardSpy.mock.lastCall?.slice(0, 2)).toEqual([AUTH, false])
    expect(screen.getByRole('button', { name: /риск на сделку.*1%/i })).toBeDefined()

    bgGate.resolve(dash({ risk_percent: '0.02' }))
    await screen.findByRole('button', { name: /риск на сделку.*2%/i })
    await act(async () => {})
    await act(async () => {})
    expect(dashboardSpy).toHaveBeenCalledTimes(2)
  })

  it('Notifications save shares Dashboard immediately, then Settings performs one stale follow-up', async () => {
    const back = installBackButton()
    const bgGate = deferred<DashboardDTO>()
    const dashboardSpy = vi.spyOn(api, 'dashboard').mockResolvedValueOnce(dash()).mockReturnValue(bgGate.promise)
    vi.spyOn(api, 'positions').mockResolvedValue(emptyPos())
    vi.spyOn(api, 'activityFeed').mockResolvedValue(emptyActivity())
    vi.spyOn(api, 'notifications').mockResolvedValue(makeNotifications())
    const saver = vi.spyOn(api, 'setNotifications').mockResolvedValue(makeNotifications({ enabled: false }))
    render(<AppShell auth={AUTH} onNotConnected={noop} />)

    fireEvent.click(tabButton('Настройки'))
    await screen.findByText('Настройки копирования')
    fireEvent.click(screen.getByRole('button', { name: /уведомления/i }))
    const toggle = await screen.findByRole('switch', { name: 'Уведомления о сделках' })
    fireEvent.click(toggle)
    await act(async () => {})
    expect(toggle.getAttribute('aria-checked')).toBe('false')
    expect(saver).toHaveBeenCalledTimes(1)

    back.press()
    await screen.findByRole('heading', { name: 'Настройки' })
    await act(async () => {})
    expect(screen.queryByLabelText('Загрузка настроек')).toBeNull()
    expect(dashboardSpy).toHaveBeenCalledTimes(2)
    bgGate.resolve(dash())
    await act(async () => {})
    expect(dashboardSpy).toHaveBeenCalledTimes(2)
  })

  it('Home pause publishes the shared Dashboard immediately while Activity still invalidates', async () => {
    const { dashboardSpy, activitySpy } = stubBaseShell(dash({ copy_state: 'active' }))
    const pauser = vi.spyOn(api, 'pause').mockResolvedValue(dash({ copy_state: 'paused' }))
    render(<AppShell auth={AUTH} onNotConnected={noop} />)

    fireEvent.click(await screen.findByRole('button', { name: /поставить на паузу/i }))
    await screen.findByRole('button', { name: /возобновить/i })
    expect(pauser).toHaveBeenCalledTimes(1)

    fireEvent.click(tabButton('Настройки'))
    await screen.findByText('Настройки копирования')
    await act(async () => {})
    expect(screen.queryByLabelText('Загрузка настроек')).toBeNull()
    expect(screen.getByText('Новые входы на паузе')).toBeDefined()
    expect(dashboardSpy).toHaveBeenCalledTimes(1)

    fireEvent.click(tabButton('Активность'))
    await screen.findByText('Событий пока нет')
    await act(async () => {})
    expect(activitySpy).toHaveBeenCalledTimes(2)
  })
})

describe('Corrective: single-flight background revalidation', () => {
  it('rapid Home reactivation while a background refresh hangs starts no second request', async () => {
    const gate = deferred<DashboardDTO>()
    const dashboardSpy = vi.spyOn(api, 'dashboard').mockResolvedValueOnce(dash()).mockReturnValue(gate.promise)
    vi.spyOn(api, 'positions').mockResolvedValue(emptyPos())

    const { rerender } = render(<HomeScreen auth={AUTH} onNotConnected={noop} active />)
    await screen.findByRole('heading', { name: 'PnL открытых позиций' })
    expect(dashboardSpy).toHaveBeenCalledTimes(1)

    const nowSpy = vi.spyOn(Date, 'now').mockReturnValue(Date.now() + HOME_REVALIDATE_MS + 5_000)
    for (let i = 0; i < 2; i += 1) {
      rerender(<HomeScreen auth={AUTH} onNotConnected={noop} active={false} />)
      rerender(<HomeScreen auth={AUTH} onNotConnected={noop} active />)
      await act(async () => {})
      expect(dashboardSpy).toHaveBeenCalledTimes(2)
    }
    nowSpy.mockRestore()
    gate.resolve(dash({ open_positions: 5 }))
    await screen.findByText('5')

    const nowSpy2 = vi.spyOn(Date, 'now').mockReturnValue(Date.now() + HOME_REVALIDATE_MS + 5_000)
    rerender(<HomeScreen auth={AUTH} onNotConnected={noop} active={false} />)
    rerender(<HomeScreen auth={AUTH} onNotConnected={noop} active />)
    nowSpy2.mockRestore()
    await act(async () => {})
    expect(dashboardSpy).toHaveBeenCalledTimes(3)
  })

  it('Positions bounces while its background refresh hangs: still one request', async () => {
    const gate = deferred<PositionPageDTO>()
    const positionsSpy = vi.spyOn(api, 'positions').mockResolvedValueOnce(emptyPos()).mockReturnValue(gate.promise)
    const { rerender } = render(<PositionsScreen auth={AUTH} active warm />)
    await screen.findByText('Нет открытых позиций')
    expect(positionsSpy).toHaveBeenCalledTimes(1)

    const nowSpy = vi.spyOn(Date, 'now').mockReturnValue(Date.now() + HOME_REVALIDATE_MS + 5_000)
    for (let i = 0; i < 2; i += 1) {
      rerender(<PositionsScreen auth={AUTH} active={false} warm />)
      rerender(<PositionsScreen auth={AUTH} active warm />)
      await act(async () => {})
      expect(positionsSpy).toHaveBeenCalledTimes(2)
    }
    nowSpy.mockRestore()
    gate.resolve(emptyPos())
    await act(async () => {})
    expect(positionsSpy).toHaveBeenCalledTimes(2)
  })
})

describe('Corrective: nested screens open at the top', () => {
  it('nested opens scrolled to top; back restores the root position', async () => {
    const back = installBackButton()
    stubBaseShell()
    vi.spyOn(api, 'risk').mockResolvedValue(makeRisk())
    render(<AppShell auth={AUTH} onNotConnected={noop} />)

    fireEvent.click(tabButton('Настройки'))
    await screen.findByText('Настройки копирования')
    const scroller = document.querySelector('.shell-content') as HTMLElement
    scroller.scrollTop = 300
    fireEvent.click(screen.getByRole('button', { name: /риск на сделку/i }))
    await screen.findByRole('button', { name: /сохранить/i })
    expect(scroller.scrollTop).toBe(0)
    scroller.scrollTop = 150
    back.press()
    expect(isHidden(await screen.findByRole('heading', { name: 'Настройки' }))).toBe(false)
    expect(scroller.scrollTop).toBe(300)
  })

  it('reopening the same nested route gets a fresh scroll slot and starts at the top', async () => {
    const back = installBackButton()
    stubBaseShell()
    vi.spyOn(api, 'risk').mockResolvedValue(makeRisk())
    render(<AppShell auth={AUTH} onNotConnected={noop} />)
    fireEvent.click(tabButton('Настройки'))
    await screen.findByText('Настройки копирования')
    const scroller = document.querySelector('.shell-content') as HTMLElement

    fireEvent.click(screen.getByRole('button', { name: /риск на сделку/i }))
    await screen.findByRole('button', { name: /сохранить/i })
    scroller.scrollTop = 180
    back.press()
    await screen.findByRole('heading', { name: 'Настройки' })
    fireEvent.click(screen.getByRole('button', { name: /риск на сделку/i }))
    await screen.findByRole('button', { name: /сохранить/i })
    expect(scroller.scrollTop).toBe(0)
  })

  it('Back restores focus to the Settings row that opened the nested screen', async () => {
    const back = installBackButton()
    stubBaseShell()
    vi.spyOn(api, 'risk').mockResolvedValue(makeRisk())
    render(<AppShell auth={AUTH} onNotConnected={noop} />)
    fireEvent.click(tabButton('Настройки'))
    await screen.findByText('Настройки копирования')
    const opener = screen.getByRole('button', { name: /риск на сделку/i })
    opener.focus()
    expect(opener).toHaveFocus()

    fireEvent.click(opener)
    await screen.findByRole('button', { name: /сохранить/i })
    back.press()
    await screen.findByRole('heading', { name: 'Настройки' })
    await waitFor(() => expect(opener).toHaveFocus())
  })
})

describe('Corrective: resource invalidation retry', () => {
  const settings = (resources: MiniAppResources, active: boolean) => (
    <SettingsScreen auth={AUTH} resources={resources} onOpen={noop} onNotConnected={noop} active={active} warm />
  )

  it('failed invalidation refresh stays stale and waits for reactivation before one retry', async () => {
    const resources = new MiniAppResources(AUTH, 'settings-retry')
    const dashboardSpy = vi.spyOn(api, 'dashboard')
      .mockResolvedValueOnce(dash())
      .mockRejectedValueOnce(new ApiError(500, 'network_error', 'down'))
      .mockResolvedValue(dash())
    const { rerender } = render(settings(resources, true))
    await screen.findByText('Настройки копирования')
    expect(dashboardSpy).toHaveBeenCalledTimes(1)

    act(() => resources.invalidate(['dashboard']))
    await act(async () => {})
    expect(dashboardSpy).toHaveBeenCalledTimes(2)
    expect(screen.queryByLabelText('Загрузка настроек')).toBeNull()
    expect(screen.getByText('Настройки копирования')).toBeDefined()
    await act(async () => {})
    expect(dashboardSpy).toHaveBeenCalledTimes(2)

    rerender(settings(resources, false))
    await act(async () => {})
    rerender(settings(resources, true))
    await act(async () => {})
    expect(dashboardSpy).toHaveBeenCalledTimes(3)
    rerender(settings(resources, false))
    await act(async () => {})
    rerender(settings(resources, true))
    await act(async () => {})
    expect(dashboardSpy).toHaveBeenCalledTimes(3)
  })
})
