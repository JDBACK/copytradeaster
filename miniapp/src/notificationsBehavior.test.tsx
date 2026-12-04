// @vitest-environment jsdom
import '@testing-library/jest-dom/vitest'
import { act } from 'react'
import { afterEach, describe, expect, it, vi } from 'vitest'
import { cleanup, fireEvent, render, screen, waitFor } from '@testing-library/react'
import { AUTH, makeNotifications } from '../test/fixtures'
import { api, ApiError } from './api'
import { MiniAppResources } from './resources'
import { NotificationsScreen } from './screens/NotificationsScreen'
import type { NotificationSettingsDTO } from './types'

afterEach(() => { cleanup(); vi.restoreAllMocks() })

const toggle = () => screen.getByRole('switch', { name: 'Уведомления о сделках' })

describe('NotificationsScreen behavior', () => {
  it('routes direct mutation invalid_session through the connected resource owner', async () => {
    const onInvalidSession = vi.fn()
    const resources = new MiniAppResources(AUTH, 'notifications-invalid-session', onInvalidSession)
    resources.publishConfirmed('notifications', makeNotifications())
    vi.spyOn(api, 'setNotifications').mockRejectedValue(new ApiError(400, 'invalid_session', 'expired session'))

    render(<NotificationsScreen auth={AUTH} resources={resources} />)
    fireEvent.click(toggle())
    await act(async () => {})
    expect(onInvalidSession).toHaveBeenCalledTimes(1)
    expect(resources.getSnapshot('notifications').data).toBeNull()
    expect(resources.mutationLocked('notifications')).toBe(false)
    expect(screen.queryByText(/настройка не изменилась/i)).toBeNull()
  })

  it('does not disable the toggle for a routine revalidation, but does during an outage', async () => {
    const resources = new MiniAppResources(AUTH, 'notifications-stale-honesty')
    resources.publishConfirmed('notifications', makeNotifications())
    resources.invalidate(['notifications'])
    vi.spyOn(api, 'notifications').mockReturnValue(new Promise<NotificationSettingsDTO>(() => {}))
    vi.spyOn(resources, 'getLiveSnapshot').mockReturnValue({ health: 'live', revision: 1, lastUpdatedAt: Date.now(), retrying: false })

    const first = render(<NotificationsScreen auth={AUTH} resources={resources} />)
    expect(screen.queryByText(/данные требуют проверки перед изменением/i)).toBeNull()
    expect(toggle()).not.toBeDisabled()
    first.unmount()

    const offline = new MiniAppResources(AUTH, 'notifications-offline-honesty')
    offline.publishConfirmed('notifications', makeNotifications())
    vi.spyOn(offline, 'getLiveSnapshot').mockReturnValue({ health: 'stale', revision: 1, lastUpdatedAt: 0, retrying: true })
    const staleRender = render(<NotificationsScreen auth={AUTH} resources={offline} />)
    expect(screen.queryByText(/данные требуют проверки перед изменением/i)).toBeNull()
    expect(toggle()).toBeDisabled()
    staleRender.unmount()

    const readFailed = new MiniAppResources(AUTH, 'notifications-read-error-honesty')
    readFailed.publishConfirmed('notifications', makeNotifications())
    vi.spyOn(readFailed, 'getLiveSnapshot').mockReturnValue({ health: 'live', revision: 2, lastUpdatedAt: Date.now(), retrying: false })
    vi.spyOn(api, 'notifications').mockRejectedValueOnce(new ApiError(0, 'network_error', 'offline'))
    await readFailed.refresh('notifications', 'strong').catch(() => {})
    render(<NotificationsScreen auth={AUTH} resources={readFailed} />)
    expect(screen.getByText(/данные требуют проверки перед изменением/i)).toBeDefined()
    expect(toggle()).toBeDisabled()
  })

  it('retains double-unknown Notifications across remount until authoritative recovery without replay', async () => {
    const resources = new MiniAppResources(AUTH, 'notifications-double-unknown')
    resources.publishConfirmed('notifications', makeNotifications())
    const setter = vi.spyOn(api, 'setNotifications').mockRejectedValue(new ApiError(0, 'network_error', 'response lost'))
    const reader = vi.spyOn(api, 'notifications')
      .mockRejectedValueOnce(new ApiError(0, 'network_error', 'verify lost'))
      .mockResolvedValueOnce(makeNotifications())

    const first = render(<NotificationsScreen auth={AUTH} resources={resources} />)
    fireEvent.click(toggle())
    await waitFor(() => expect(resources.mutationState('notifications')).toBe('unknown'))
    expect(setter).toHaveBeenCalledTimes(1)
    first.unmount()

    render(<NotificationsScreen auth={AUTH} resources={resources} />)
    expect(toggle()).toBeDisabled()
    await waitFor(() => expect(reader).toHaveBeenCalledTimes(2), { timeout: 3000 })
    await waitFor(() => expect(resources.mutationState('notifications')).toBeNull())
    expect(setter).toHaveBeenCalledTimes(1)
    expect(toggle()).toBeEnabled()
  })
})
