// @vitest-environment jsdom
import '@testing-library/jest-dom/vitest'
import { act, StrictMode } from 'react'
import { afterEach, describe, expect, it, vi } from 'vitest'
import { cleanup, render, screen, waitFor } from '@testing-library/react'
import { api, ApiError } from './api'
import { MiniAppResources } from './resources'
import type { DashboardDTO, PositionPageDTO } from './types'
import { useResource } from './useResource'
import { useSelfHeal } from './useSelfHeal'
import { useUnknownMutationResolver } from './useMutation'
import { applyLiveUpdate, AUTH, deferred, flush, makeDashboard, makePositionPage } from '../test/fixtures'

const page = (count: number) =>
  makePositionPage({ count, snapshot_captured_at: `2026-09-07T12:00:${String(count).padStart(2, '0')}+00:00` })

function Probe({ resources, name, active = true, foregroundSignal = 0 }: {
  resources: MiniAppResources; name: string; active?: boolean; foregroundSignal?: number
}) {
  const { snapshot } = useResource({ resources, key: 'positions', active, foregroundSignal })
  return (
    <div data-testid={name}>
      {snapshot.data ? `ready:${snapshot.data.count}` : snapshot.error ? `error:${snapshot.error}` : 'loading'}
    </div>
  )
}

afterEach(() => { cleanup(); vi.restoreAllMocks() })

describe('useResource lifecycle', () => {
  it('reaches ready in StrictMode with one shared initial API call', async () => {
    const gate = deferred<PositionPageDTO>()
    const positions = vi.spyOn(api, 'positions').mockReturnValue(gate.promise)
    const resources = new MiniAppResources(AUTH, 'scope-strict')

    render(<StrictMode><Probe resources={resources} name="probe" /></StrictMode>)
    await waitFor(() => expect(positions).toHaveBeenCalledTimes(1))
    gate.resolve(page(1))
    expect(await screen.findByText('ready:1')).toBeInTheDocument()
    expect(positions).toHaveBeenCalledTimes(1)
  })

  it('shares one owner flight across two consumers and does not abort it when one unmounts', async () => {
    const gate = deferred<PositionPageDTO>()
    let signal: AbortSignal | undefined
    const positions = vi.spyOn(api, 'positions').mockImplementation((_a, _r, o) => { signal = o?.signal; return gate.promise })
    const resources = new MiniAppResources(AUTH, 'scope-shared')

    const { rerender } = render(<><Probe resources={resources} name="first" /><Probe resources={resources} name="second" /></>)
    await waitFor(() => expect(positions).toHaveBeenCalledTimes(1))
    expect(signal?.aborted).toBe(false)

    rerender(<Probe resources={resources} name="second" />)
    expect(screen.queryByTestId('first')).toBeNull()
    expect(signal?.aborted).toBe(false)

    gate.resolve(page(2))
    expect(await screen.findByText('ready:2')).toBeInTheDocument()
    expect(positions).toHaveBeenCalledTimes(1)
    expect(signal?.aborted).toBe(false)
  })

  it('releases a screen-owned flight after the last consumer unmounts', async () => {
    const gate = deferred<PositionPageDTO>()
    let signal: AbortSignal | undefined
    vi.spyOn(api, 'positions').mockImplementation((_a, _r, o) => { signal = o?.signal; return gate.promise })
    const view = render(<Probe resources={new MiniAppResources(AUTH, 'scope-last-consumer')} name="probe" />)
    await waitFor(() => expect(signal).toBeDefined())
    expect(signal?.aborted).toBe(false)

    view.unmount()
    await flush(1)
    expect(signal?.aborted).toBe(true)
    gate.resolve(page(1))
  })

  it('does not release a mutation-protected reconciliation flight on unmount', async () => {
    const resources = new MiniAppResources(AUTH, 'scope-protected-consumer')
    const dashboardGate = deferred<DashboardDTO>()
    let dashboardSignal: AbortSignal | undefined
    vi.spyOn(api, 'dashboard').mockImplementation((_a, _r, o) => { dashboardSignal = o?.signal; return dashboardGate.promise })
    const release = resources.acquireMutation('pause-resume')
    const unsubscribe = resources.subscribe('dashboard', () => {})
    void resources.ensure('dashboard', { strength: 'strong', force: true }).catch(() => {})
    await flush(1)
    unsubscribe()
    await flush(1)
    expect(dashboardSignal?.aborted).toBe(false)
    release?.()
    resources.cancelUnobservedRead('dashboard', 'strong')
    expect(dashboardSignal?.aborted).toBe(true)
    dashboardGate.resolve(makeDashboard({ copy_state: 'active' }))
  })

  it('performs exactly one follow-up after active invalidation lands during an in-flight read', async () => {
    const first = deferred<PositionPageDTO>()
    const followup = deferred<PositionPageDTO>()
    const positions = vi.spyOn(api, 'positions').mockReturnValueOnce(first.promise).mockReturnValueOnce(followup.promise)
    const resources = new MiniAppResources(AUTH, 'scope-invalidate')

    render(<Probe resources={resources} name="probe" />)
    await waitFor(() => expect(positions).toHaveBeenCalledTimes(1))
    resources.invalidate(['positions'])
    expect(positions).toHaveBeenCalledTimes(1)

    first.resolve(page(1))
    await waitFor(() => expect(positions).toHaveBeenCalledTimes(2))
    expect(screen.getByTestId('probe')).toHaveTextContent('loading')
    followup.resolve(page(2))
    expect(await screen.findByText('ready:2')).toBeInTheDocument()
    expect(positions).toHaveBeenCalledTimes(2)
  })

  it('does not self-loop after a failed read and retries only on reactivation', async () => {
    const positions = vi.spyOn(api, 'positions')
      .mockRejectedValueOnce(new ApiError(0, 'network_error', 'down'))
      .mockResolvedValueOnce(page(3))
    const resources = new MiniAppResources(AUTH, 'scope-retry')

    const { rerender } = render(<Probe resources={resources} name="probe" active />)
    expect(await screen.findByText('error:network_error')).toBeInTheDocument()
    await flush(1)
    expect(positions).toHaveBeenCalledTimes(1)

    rerender(<Probe resources={resources} name="probe" active={false} />)
    expect(positions).toHaveBeenCalledTimes(1)
    rerender(<Probe resources={resources} name="probe" active />)
    expect(await screen.findByText('ready:3')).toBeInTheDocument()
    expect(positions).toHaveBeenCalledTimes(2)
  })

  it('retries a failed read on a new foreground signal without self-looping', async () => {
    const positions = vi.spyOn(api, 'positions')
      .mockRejectedValueOnce(new ApiError(0, 'network_error', 'down'))
      .mockResolvedValueOnce(page(4))
    const resources = new MiniAppResources(AUTH, 'scope-foreground')

    const { rerender } = render(<Probe resources={resources} name="probe" active foregroundSignal={0} />)
    expect(await screen.findByText('error:network_error')).toBeInTheDocument()
    await flush(1)
    expect(positions).toHaveBeenCalledTimes(1)

    rerender(<Probe resources={resources} name="probe" active foregroundSignal={1} />)
    expect(await screen.findByText('ready:4')).toBeInTheDocument()
    expect(positions).toHaveBeenCalledTimes(2)
  })

  it('widens the self-heal delay while failures repeat', async () => {
    vi.useFakeTimers()
    try {
      const positions = vi.spyOn(api, 'positions').mockRejectedValue(new ApiError(0, 'network_error', 'down'))
      render(<Probe resources={new MiniAppResources(AUTH, 'scope-self-heal-ladder')} name="probe" active />)

      await act(async () => {})
      expect(positions).toHaveBeenCalledTimes(1)
      await act(async () => { await vi.advanceTimersByTimeAsync(1_000) })
      expect(positions).toHaveBeenCalledTimes(2)
      await act(async () => { await vi.advanceTimersByTimeAsync(1_000) })
      expect(positions).toHaveBeenCalledTimes(2)
      await act(async () => { await vi.advanceTimersByTimeAsync(1_000) })
      expect(positions).toHaveBeenCalledTimes(3)
    } finally {
      vi.useRealTimers()
    }
  })

  it('a hidden keep-alive consumer is not re-read by a live invalidation', async () => {
    const positions = vi.spyOn(api, 'positions').mockResolvedValue(page(5))
    const resources = new MiniAppResources(AUTH, 'scope-hidden-live')
    const { rerender } = render(<Probe resources={resources} name="probe" active={false} />)
    await waitFor(() => expect(positions).toHaveBeenCalledTimes(1))

    applyLiveUpdate(resources, { resources: ['positions'], revision: 1, source: 'rest' })
    await act(async () => {})
    expect(positions).toHaveBeenCalledTimes(1)

    rerender(<Probe resources={resources} name="probe" active />)
    await waitFor(() => expect(positions).toHaveBeenCalledTimes(2))
  })

  it('backs off repeated activation retries after consecutive failures', async () => {
    let now = 10_000
    vi.spyOn(Date, 'now').mockImplementation(() => now)
    const positions = vi.spyOn(api, 'positions').mockRejectedValue(new ApiError(0, 'network_error', 'down'))
    const resources = new MiniAppResources(AUTH, 'scope-retry-backoff')
    const { rerender } = render(<Probe resources={resources} name="probe" active />)

    expect(await screen.findByText('error:network_error')).toBeInTheDocument()
    const toggle = () => {
      rerender(<Probe resources={resources} name="probe" active={false} />)
      rerender(<Probe resources={resources} name="probe" active />)
    }
    toggle()
    await waitFor(() => expect(positions).toHaveBeenCalledTimes(2))
    now += 500
    toggle()
    await flush(1)
    expect(positions).toHaveBeenCalledTimes(2)
    now += 600
    toggle()
    await waitFor(() => expect(positions).toHaveBeenCalledTimes(3))
  })

  it('does not self-loop a failed stale refresh and retries only after reactivation', async () => {
    const positions = vi.spyOn(api, 'positions')
      .mockResolvedValueOnce(page(1))
      .mockRejectedValueOnce(new ApiError(0, 'network_error', 'down'))
      .mockResolvedValueOnce(page(2))
    const resources = new MiniAppResources(AUTH, 'scope-stale-retry')

    const { rerender } = render(<Probe resources={resources} name="probe" active />)
    expect(await screen.findByText('ready:1')).toBeInTheDocument()

    resources.invalidate(['positions'])
    await waitFor(() => expect(resources.getSnapshot('positions').error).toBe('network_error'))
    await flush()
    expect(positions).toHaveBeenCalledTimes(2)
    expect(screen.getByTestId('probe')).toHaveTextContent('ready:1')

    rerender(<Probe resources={resources} name="probe" active={false} />)
    rerender(<Probe resources={resources} name="probe" active />)
    expect(await screen.findByText('ready:2')).toBeInTheDocument()
    expect(positions).toHaveBeenCalledTimes(3)
  })

  it('dispose aborts the owner flight and fences a late publication', async () => {
    const gate = deferred<PositionPageDTO>()
    let signal: AbortSignal | undefined
    const positions = vi.spyOn(api, 'positions').mockImplementation((_a, _r, o) => { signal = o?.signal; return gate.promise })
    const resources = new MiniAppResources(AUTH, 'scope-dispose')

    render(<Probe resources={resources} name="probe" />)
    await waitFor(() => expect(positions).toHaveBeenCalledTimes(1))
    expect(signal?.aborted).toBe(false)

    resources.dispose()
    expect(signal?.aborted).toBe(true)
    gate.resolve(page(9))
    await flush()
    expect(resources.getSnapshot('positions').data).toBeNull()
    expect(screen.getByTestId('probe')).not.toHaveTextContent('ready:9')
    expect(positions).toHaveBeenCalledTimes(1)
  })

  it('does not let mark-price live ticks starve self-heal while an unknown lock protects the resource', async () => {
    vi.useFakeTimers()
    try {
      const resources = new MiniAppResources(AUTH, 'scope-f1a')
      const dashSpy = vi.spyOn(api, 'dashboard')
        .mockRejectedValueOnce(new ApiError(0, 'network_error', 'down'))
        .mockResolvedValue(makeDashboard({ copy_state: 'paused' }))

      function LockedHome() {
        const { snapshot } = useResource({ resources, key: 'dashboard', active: true, strength: 'strong' })
        useUnknownMutationResolver({ resources, mutationKey: 'pause-resume', snapshot })
        return <div data-testid="lock">{resources.mutationState('pause-resume')}</div>
      }

      render(<LockedHome />)
      await act(async () => {})
      expect(dashSpy).toHaveBeenCalledTimes(1)
      const release = resources.acquireMutation('pause-resume')
      expect(resources.markMutationUnknown('pause-resume', 'pause')).toBe(true)
      release?.()
      expect(resources.mutationState('pause-resume')).toBe('unknown')

      for (let i = 1; i <= 5; i += 1) {
        await act(async () => { await vi.advanceTimersByTimeAsync(400) })
        await act(async () => { applyLiveUpdate(resources, { resources: ['dashboard'], revision: i, source: 'mark-price' }) })
      }
      await act(async () => {})
      expect(dashSpy.mock.calls.length).toBeGreaterThanOrEqual(2)
      expect(resources.mutationState('pause-resume')).toBeNull()
    } finally {
      vi.useRealTimers()
    }
  })

  it('arms self-heal after a hidden warm read followed by a hidden failure before activation', async () => {
    vi.useFakeTimers()
    try {
      const onRetry = vi.fn()
      function Harness(props: { active: boolean; receivedAt: number; error: string | null }) {
        useSelfHeal({ enabled: true, inflight: false, onRetry, ...props })
        return null
      }
      const { rerender } = render(<Harness active={false} receivedAt={0} error={null} />)
      rerender(<Harness active={false} receivedAt={1_000} error={null} />)
      rerender(<Harness active={false} receivedAt={1_000} error="network_error" />)
      rerender(<Harness active={true} receivedAt={1_000} error="network_error" />)

      await act(async () => { await vi.advanceTimersByTimeAsync(1_000) })
      expect(onRetry).toHaveBeenCalledTimes(1)
    } finally {
      vi.useRealTimers()
    }
  })
})
