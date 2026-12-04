// @vitest-environment jsdom
import '@testing-library/jest-dom/vitest'
import { useRef } from 'react'
import { afterEach, describe, expect, it, vi } from 'vitest'
import { act, cleanup, fireEvent, render, screen, waitFor } from '@testing-library/react'
import { api, ApiError } from './api'
import { AppShell } from './components/AppShell'
import { PullToRefresh } from './components/PullToRefresh'
import { MiniAppResources } from './resources'
import { AUTH, installTelegramSession, makeDashboard, makePositionPage, makeStatus, noop } from '../test/fixtures'

afterEach(() => {
  cleanup()
  vi.restoreAllMocks()
  delete (window as unknown as { Telegram?: unknown }).Telegram
})

function PullView({ onRefresh }: { onRefresh: () => Promise<unknown> }) {
  const scroller = useRef<HTMLDivElement | null>(null)
  return (
    <div className="shell">
      <PullToRefresh scroller={scroller} onRefresh={onRefresh} />
      <div className="shell-content" ref={scroller}><p>content</p></div>
    </div>
  )
}

function renderPull(onRefresh: () => Promise<unknown> = async () => {}) {
  const { container } = render(<PullView onRefresh={onRefresh} />)
  return {
    scroller: container.querySelector('.shell-content') as HTMLElement,
    indicator: container.querySelector('.pull-refresh') as HTMLElement,
    shell: container.querySelector('.shell') as HTMLElement,
  }
}

function pull(element: HTMLElement, distance: number) {
  fireEvent.touchStart(element, { touches: [{ clientX: 10, clientY: 100 }] })
  fireEvent.touchMove(element, { touches: [{ clientX: 10, clientY: 100 + distance }] })
}

describe('pull-to-refresh behavior', () => {
  it('stays invisible at rest, tracks distance live, and becomes ready at threshold', () => {
    const { scroller, indicator, shell } = renderPull()
    expect(indicator.getAttribute('data-phase')).toBe('idle')
    expect(shell.style.getPropertyValue('--pull-distance')).toBe('0px')
    expect(shell.style.getPropertyValue('--pull-progress')).toBe('0')

    pull(scroller, 30)
    expect(indicator.getAttribute('data-phase')).toBe('pulling')
    expect(shell.style.getPropertyValue('--pull-distance')).toBe('30px')
    expect(shell.style.getPropertyValue('--pull-progress')).toBe('0.46875')
    expect(shell.style.getPropertyValue('--pull-ease')).toBe('0ms')
    expect(screen.queryByText('Отпустите для обновления')).toBeNull()

    fireEvent.touchMove(scroller, { touches: [{ clientX: 10, clientY: 180 }] })
    expect(indicator.getAttribute('data-phase')).toBe('ready')
    expect(screen.getByText('Отпустите для обновления')).toBeDefined()
  })

  it('triggers haptic at threshold, eases gap shut on release, and hands vertical swipes back to Telegram', () => {
    const impact = vi.fn()
    const disableVerticalSwipes = vi.fn()
    const enableVerticalSwipes = vi.fn()
    installTelegramSession('t', {
      HapticFeedback: { impactOccurred: impact },
      disableVerticalSwipes,
      enableVerticalSwipes,
    })
    const { scroller, shell } = renderPull(vi.fn().mockResolvedValue(undefined))

    pull(scroller, 80)
    expect(disableVerticalSwipes).toHaveBeenCalled()
    expect(impact).toHaveBeenCalledTimes(1)
    expect(impact).toHaveBeenCalledWith('light')
    expect(shell.style.getPropertyValue('--pull-progress')).toBe('1')
    expect(shell.style.getPropertyValue('--pull-ease')).toBe('0ms')

    fireEvent.touchEnd(scroller)
    expect(enableVerticalSwipes).toHaveBeenCalled()
    expect(shell.style.getPropertyValue('--pull-ease')).toBe('260ms')
    expect(shell.style.getPropertyValue('--pull-distance')).toBe('44px')
  })

  it('refreshes once on release past threshold and folds back afterwards', async () => {
    const onRefresh = vi.fn().mockResolvedValue(undefined)
    const { scroller, indicator } = renderPull(onRefresh)

    pull(scroller, 80)
    fireEvent.touchEnd(scroller)
    expect(onRefresh).toHaveBeenCalledTimes(1)
    expect(indicator.getAttribute('data-phase')).toBe('refreshing')
    expect(screen.getByText('Обновляем…')).toBeDefined()

    await waitFor(() => expect(indicator.getAttribute('data-phase')).toBe('idle'), { timeout: 2000 })
    expect(onRefresh).toHaveBeenCalledTimes(1)
  })

  it('ignores short pulls and never arms when scrolled away from the top', () => {
    const onRefresh = vi.fn()
    const { scroller, indicator } = renderPull(onRefresh)
    pull(scroller, 20)
    fireEvent.touchEnd(scroller)
    expect(onRefresh).not.toHaveBeenCalled()
    expect(indicator.getAttribute('data-phase')).toBe('idle')

    scroller.scrollTop = 240
    pull(scroller, 120)
    fireEvent.touchEnd(scroller)
    expect(onRefresh).not.toHaveBeenCalled()
  })

  it('the shell pull re-reads mounted screens authoritatively and reports failures', async () => {
    const resources = new MiniAppResources(AUTH, 'pull-shell')
    const loader = vi.spyOn(api, 'dashboard').mockResolvedValue(makeDashboard({ copy_state: 'active', open_positions: 0 }))
    vi.spyOn(api, 'positions').mockResolvedValue(makePositionPage({ snapshot_captured_at: null }))
    vi.spyOn(api, 'status').mockResolvedValue(makeStatus())
    const { container } = render(<AppShell auth={AUTH} resources={resources} onNotConnected={noop} accountMasked={null} />)
    await waitFor(() => expect(loader).toHaveBeenCalledTimes(1))

    const scroller = container.querySelector('.shell-content') as HTMLElement
    pull(scroller, 90)
    await act(async () => { fireEvent.touchEnd(scroller) })
    await waitFor(() => expect(loader.mock.calls.length).toBeGreaterThanOrEqual(2), { timeout: 3000 })
    expect(loader.mock.calls.at(-1)?.[1]).toBe(true)

    loader.mockRejectedValue(new ApiError(0, 'network_error', 'down'))
    await expect(resources.pullRefresh()).rejects.toThrow('pull refresh incomplete')
  })
})
