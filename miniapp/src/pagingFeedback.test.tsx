// @vitest-environment jsdom
import '@testing-library/jest-dom/vitest'
import { afterEach, describe, expect, it, vi } from 'vitest'
import { act, cleanup, fireEvent, render, screen, waitFor } from '@testing-library/react'
import { AUTH, deferred, makeActivityFeed } from '../test/fixtures'
import { api } from './api'
import { MiniAppResources } from './resources'
import { ActivityScreen } from './screens/ActivityScreen'
import type { ActivityFeedPage } from './types'

const feed = (overrides: Partial<ActivityFeedPage> = {}): ActivityFeedPage => makeActivityFeed({
  items: [{ event_ref: 'evt-1', kind: 'COPY_RESUMED', trade_ref: null, occurred_at: '2026-09-10T12:00:00Z', facts: {}, text: 'Копирование возобновлено.' }],
  next_cursor: 'v1:next', high_water: 1, latest_seq: 1, ...overrides,
})

afterEach(() => { cleanup(); vi.restoreAllMocks() })

describe('обратная связь по нажатию, а не по фоновой работе', () => {
  it('фоновая перечитка не переключает кнопку в «Загружаем…»', async () => {
    const resources = new MiniAppResources(AUTH, 'paging-quiet')
    const gate = deferred<ActivityFeedPage>()
    vi.spyOn(api, 'activityFeed').mockResolvedValueOnce(feed()).mockReturnValueOnce(gate.promise)

    render(<ActivityScreen auth={AUTH} resources={resources} />)
    await screen.findByRole('button', { name: 'Показать ещё' })

    act(() => { void resources.history.load({ kind: 'feed', filter: 'all' }, 'refresh').catch(() => {}) })
    await waitFor(() => expect(resources.history.get({ kind: 'feed', filter: 'all' }).loading).toBe(true))
    expect(screen.getByRole('button', { name: 'Показать ещё' })).toBeEnabled()

    fireEvent.click(screen.getByRole('button', { name: 'Показать ещё' }))
    expect(await screen.findByRole('button', { name: 'Загружаем…' })).toBeDisabled()

    await act(async () => { gate.resolve(feed({ next_cursor: null })) })
    await waitFor(() => expect(screen.queryByRole('button', { name: /Загружаем/ })).toBeNull())
  })
})
