// @vitest-environment jsdom
import '@testing-library/jest-dom/vitest'
import { act } from 'react'
import { afterEach, describe, expect, it, vi } from 'vitest'
import { cleanup, render, screen, waitFor } from '@testing-library/react'
import {
  AUTH, deferred, installTelegramSession, makeActivityFeed, makeDashboard, makePositionPage, makeSession,
} from '../test/fixtures'
import App from './App'
import { api, ApiError } from './api'
import { ActivityScreen } from './screens/ActivityScreen'
import { MiniAppResources } from './resources'
import { ResourceScopeContext } from './resourceScopeContext'
import type { ActivityFeedPage } from './types'

afterEach(() => {
  cleanup()
  vi.restoreAllMocks()
  delete (window as unknown as { Telegram?: unknown }).Telegram
})

const feedPage = (title: string): ActivityFeedPage => makeActivityFeed({
  items: [{ event_ref: title, text: title, kind: 'SYSTEM_STATUS', trade_ref: null, facts: {}, occurred_at: '2026-09-07T12:01:00+00:00' }],
  high_water: 1, latest_seq: 1,
})

describe('Activity direct invalid-session boundary', () => {
  it.each([
    new ApiError(401, 'unauthorized', 'expired'),
    new ApiError(500, 'invalid_session', 'expired'),
  ])('routes %s to the App invalid gate with one Activity request', async (error) => {
    installTelegramSession('test-init', { setHeaderColor: vi.fn(), setBackgroundColor: vi.fn() })
    vi.spyOn(api, 'session').mockResolvedValue(makeSession({ connection_state: 'connected', account_connected: true, account_masked: '0xABC…DEF' }))
    vi.spyOn(api, 'dashboard').mockResolvedValue(makeDashboard({ open_positions: 0 }))
    vi.spyOn(api, 'positions').mockResolvedValue(makePositionPage())
    const activity = vi.spyOn(api, 'activityFeed').mockRejectedValue(error)

    render(<App />)
    await screen.findByRole('heading', { name: 'Откройте из бота' })
    expect(activity).toHaveBeenCalledTimes(1)
    expect(screen.getAllByRole('heading', { name: 'Откройте из бота' })).toHaveLength(1)
  })

  it('replaces Activity truth on resource-scope change and fences a late old success', async () => {
    const firstScope = new MiniAppResources(AUTH, 'activity-scope-old')
    const secondScope = new MiniAppResources(AUTH, 'activity-scope-new')
    const oldGate = deferred<ActivityFeedPage>()
    const oldSignals: AbortSignal[] = []
    const activity = vi.spyOn(api, 'activityFeed')
      .mockImplementationOnce((_a, _f, _p, options) => {
        if (options?.signal) oldSignals.push(options.signal)
        return oldGate.promise
      })
      .mockResolvedValueOnce(feedPage('NEW SCOPE EVENT'))

    const { rerender } = render(
      <ResourceScopeContext.Provider value={firstScope}><ActivityScreen auth={AUTH} /></ResourceScopeContext.Provider>,
    )
    await waitFor(() => expect(activity).toHaveBeenCalledTimes(1))
    expect(screen.getByLabelText('Загрузка журнала')).toBeDefined()

    rerender(
      <ResourceScopeContext.Provider value={secondScope}><ActivityScreen auth={AUTH} /></ResourceScopeContext.Provider>,
    )
    await waitFor(() => expect(activity).toHaveBeenCalledTimes(2))
    expect(oldSignals).toHaveLength(1)
    expect(oldSignals[0]?.aborted).toBe(true)
    await screen.findByText('NEW SCOPE EVENT')

    await act(async () => { oldGate.resolve(feedPage('OLD SCOPE EVENT')); await Promise.resolve() })
    expect(screen.queryByText('OLD SCOPE EVENT')).toBeNull()
    expect(screen.getByText('NEW SCOPE EVENT')).toBeDefined()
    expect(activity).toHaveBeenCalledTimes(2)
  })
})
