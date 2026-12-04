// @vitest-environment jsdom
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
import { api, ApiError } from './api'
import {
  MiniAppLiveSession,
  WS_CLOSE_POLICY_VIOLATION,
  WS_CLOSE_REVOKED,
  WS_CLOSE_SUPERSEDED,
  WS_CLOSE_UNAUTHORIZED,
} from './live'
import { flush } from '../test/fixtures'

class FakeWebSocket {
  static instances: FakeWebSocket[] = []
  readonly url: string
  readonly sent: string[] = []
  closed = false
  onopen: (() => void) | null = null
  onmessage: ((event: MessageEvent) => void) | null = null
  onerror: (() => void) | null = null
  onclose: ((event?: CloseEvent) => void) | null = null

  constructor(url: string) {
    this.url = url
    FakeWebSocket.instances.push(this)
  }
  open() { this.onopen?.() }
  send(payload: string) { this.sent.push(payload) }
  close(code = 1000) {
    if (this.closed) return
    this.closed = true
    this.onclose?.({ code } as CloseEvent)
  }
  message(payload: Record<string, unknown>) {
    this.onmessage?.({ data: JSON.stringify(payload) } as MessageEvent)
  }
}

const startSession = async (onUpdate = vi.fn(), onInvalid = vi.fn()) => {
  const session = new MiniAppLiveSession({ initData: 'signed' }, onUpdate, onInvalid)
  session.start()
  await flush()
  return { session, onUpdate, onInvalid, socket: () => FakeWebSocket.instances[0] }
}

describe('MiniAppLiveSession', () => {
  beforeEach(() => {
    vi.useFakeTimers()
    FakeWebSocket.instances = []
    vi.stubGlobal('WebSocket', FakeWebSocket)
    vi.spyOn(api, 'liveTicket').mockResolvedValue({ ticket: 'ticket-1', expires_in: 20 })
  })

  afterEach(() => {
    vi.restoreAllMocks()
    vi.unstubAllGlobals()
    vi.useRealTimers()
  })

  it('connects without ?ticket= query param and sends first-frame auth on open (SEC-06 / Seam D)', async () => {
    const { session, socket } = await startSession()
    expect(socket().url).not.toContain('ticket=')
    expect(new URL(socket().url).pathname).toBe('/miniapp/api/live')
    expect(socket().sent).toHaveLength(0)

    socket().open()
    expect(socket().sent).toEqual([JSON.stringify({ type: 'auth', ticket: 'ticket-1' })])
    session.dispose()
  })

  it('does not trigger a cold-start revisionGap reconciliation on initial hello with revision >= 2 (P0-FE-HELLO)', async () => {
    const { session, onUpdate, socket } = await startSession()
    socket().open()
    socket().message({ type: 'hello', epoch: 'run-1', revision: 5, health: 'live', updated_at: '2026-09-10T03:00:00Z' })
    expect(session.getSnapshot()).toMatchObject({ health: 'live', revision: 5 })
    expect(onUpdate).not.toHaveBeenCalled()

    socket().message({ type: 'update', epoch: 'run-1', revision: 6, resources: ['positions'] })
    expect(onUpdate).toHaveBeenCalledWith({ resources: ['positions'], revision: 6 })

    socket().message({ type: 'update', epoch: 'run-1', revision: 8, resources: ['history'] })
    expect(onUpdate).toHaveBeenCalledTimes(2)
    expect(onUpdate.mock.calls[1]?.[0]?.resources).toContain('dashboard')
    session.dispose()
  })

  it('accepts hello and one newer update while ignoring duplicate/out-of-order revisions', async () => {
    const { session, onUpdate, socket } = await startSession()
    socket().message({ type: 'hello', revision: 0, health: 'live', updated_at: '2026-09-10T03:00:00Z' })
    socket().message({ type: 'update', revision: 1, resources: ['positions'] })
    socket().message({ type: 'update', revision: 1, resources: ['dashboard'] })
    socket().message({ type: 'update', revision: 0, resources: ['history'] })

    expect(session.getSnapshot()).toMatchObject({ health: 'live', revision: 1 })
    expect(onUpdate).toHaveBeenCalledTimes(1)
    expect(onUpdate).toHaveBeenCalledWith({ resources: ['positions'], revision: 1 })
    session.dispose()
  })

  it('preserves snapshot source and capture boundary on an ordinary update', async () => {
    const { session, onUpdate, socket } = await startSession()
    socket().message({ type: 'hello', revision: 0, health: 'live', updated_at: '2026-09-10T03:00:00Z' })
    socket().message({
      type: 'update', revision: 1, resources: ['dashboard', 'positions'],
      source: 'rest', captured_at: '2026-09-10T03:00:01.123456+00:00',
    })
    expect(onUpdate).toHaveBeenCalledWith({
      resources: ['dashboard', 'positions'], revision: 1, source: 'rest',
      capturedAt: '2026-09-10T03:00:01.123456+00:00',
    })
    session.dispose()
  })

  it('turns a revision gap into one full live-resource reconciliation', async () => {
    const { session, onUpdate, socket } = await startSession()
    socket().message({ type: 'hello', revision: 0, health: 'live', updated_at: '2026-09-10T03:00:00Z' })
    socket().message({ type: 'update', revision: 2, resources: ['history'] })
    expect(onUpdate).toHaveBeenCalledTimes(1)
    expect(onUpdate.mock.calls[0]?.[0]?.resources).toEqual(expect.arrayContaining(['dashboard', 'positions', 'history']))
    session.dispose()
  })

  it('reconciles missed revisions announced by a reconnect hello', async () => {
    const { session, onUpdate } = await startSession()
    FakeWebSocket.instances[0].message({ type: 'hello', revision: 1, health: 'live', updated_at: '2026-09-10T03:00:00Z' })
    session.retryNow()
    await flush()
    FakeWebSocket.instances[1].message({ type: 'hello', revision: 4, health: 'live', updated_at: '2026-09-10T03:00:03Z' })
    expect(onUpdate).toHaveBeenCalledTimes(1)
    expect(onUpdate.mock.calls[0]?.[0]?.revision).toBe(4)
    session.dispose()
  })

  it('does not move last-good age forward on health-only frames', async () => {
    const { session, socket } = await startSession()
    socket().message({ type: 'hello', revision: 0, health: 'live', updated_at: '2026-09-10T03:00:00Z' })
    const lastGood = session.getSnapshot().lastUpdatedAt
    socket().message({ type: 'health', revision: 1, health: 'reconnecting' })
    expect(session.getSnapshot().lastUpdatedAt).toBe(lastGood)
    session.dispose()
  })

  it('application heartbeat resets the half-open watchdog without publishing a data update', async () => {
    const { session, onUpdate, socket } = await startSession()
    socket().message({ type: 'hello', revision: 0, health: 'live', updated_at: '2026-09-10T03:00:00Z' })
    vi.advanceTimersByTime(29_000)
    socket().message({ type: 'heartbeat', revision: 0 })
    vi.advanceTimersByTime(29_000)
    expect(socket().closed).toBe(false)
    expect(onUpdate).not.toHaveBeenCalled()
    session.dispose()
  })

  it('manual retry fences the old close callback and creates only one replacement socket', async () => {
    const { session } = await startSession()
    expect(FakeWebSocket.instances).toHaveLength(1)
    session.retryNow()
    await flush()
    expect(FakeWebSocket.instances).toHaveLength(2)
    vi.advanceTimersByTime(2_000)
    await flush()
    expect(FakeWebSocket.instances).toHaveLength(2)
    session.dispose()
  })

  it('manual retry restarts the stale deadline instead of inheriting the old connection timer', async () => {
    const { session } = await startSession()
    vi.advanceTimersByTime(10_000)
    session.retryNow()
    await flush()
    vi.advanceTimersByTime(3_000)
    expect(session.getSnapshot().health).not.toBe('stale')
    session.dispose()
  })

  it('re-baselines on a restarted backend epoch instead of latching stale on lower revisions', async () => {
    const { session, onUpdate } = await startSession()
    FakeWebSocket.instances[0].message({ type: 'hello', epoch: 'run-1', revision: 20, health: 'live', updated_at: '2026-09-10T03:00:00Z' })
    expect(onUpdate).not.toHaveBeenCalled()
    FakeWebSocket.instances[0].message({ type: 'health', epoch: 'run-1', revision: 21, health: 'reconnecting' })
    await vi.advanceTimersByTimeAsync(12_100)
    expect(session.getSnapshot().health).toBe('stale')

    session.retryNow()
    await flush()
    FakeWebSocket.instances[1].message({ type: 'hello', epoch: 'run-2', revision: 1, health: 'reconnecting', updated_at: '2026-09-10T03:05:00Z' })
    FakeWebSocket.instances[1].message({ type: 'health', epoch: 'run-2', revision: 2, health: 'live' })

    expect(session.getSnapshot()).toMatchObject({ health: 'live', revision: 2 })
    expect(onUpdate).toHaveBeenCalledTimes(1)
    expect(onUpdate.mock.calls[0]?.[0]?.revision).toBe(1)
    expect(onUpdate.mock.calls[0]?.[0]?.resources).toEqual(expect.arrayContaining(['dashboard', 'positions']))
    session.dispose()
  })

  it('surfaces a failing reconnect only after the grace window, then goes stale', async () => {
    const { session, socket } = await startSession()
    socket().message({ type: 'hello', revision: 1, health: 'live', updated_at: '2026-09-10T03:00:00Z' })
    vi.mocked(api.liveTicket).mockRejectedValue(new ApiError(0, 'network_error', 'offline'))

    socket().close()
    expect(session.getSnapshot().health).toBe('live')
    await vi.advanceTimersByTimeAsync(3_000)
    expect(session.getSnapshot().health).toBe('reconnecting')
    await vi.advanceTimersByTimeAsync(12_100)
    expect(session.getSnapshot().health).toBe('stale')
    await vi.advanceTimersByTimeAsync(20_000)
    expect(session.getSnapshot().health).toBe('stale')
    session.dispose()
  })

  it('never flashes anything when a dropped socket reconnects within the grace window', async () => {
    const { session } = await startSession()
    FakeWebSocket.instances[0].message({ type: 'hello', revision: 1, health: 'live', updated_at: '2026-09-10T03:00:00Z' })
    FakeWebSocket.instances[0].close()
    await vi.advanceTimersByTimeAsync(1_000)
    FakeWebSocket.instances[1].message({ type: 'hello', revision: 2, health: 'live', updated_at: '2026-09-10T03:01:00Z' })
    await vi.advanceTimersByTimeAsync(5_000)
    expect(session.getSnapshot().health).toBe('live')
    session.dispose()
  })

  it.each([
    [401, 'invalid_session', 'expired'],
    [403, 'live_scope_unavailable', 'disconnected'],
  ])('terminates on ticket HTTP %i %s without polling forever', async (status, code, msg) => {
    const ticketSpy = vi.mocked(api.liveTicket).mockRejectedValue(new ApiError(status, code, msg))
    const { session, onInvalid } = await startSession()
    expect(onInvalid).toHaveBeenCalledTimes(1)
    expect(FakeWebSocket.instances).toHaveLength(0)
    expect(session.getSnapshot().retrying).toBe(false)
    await vi.advanceTimersByTimeAsync(60_000)
    expect(ticketSpy).toHaveBeenCalledTimes(1)
    session.dispose()
  })

  it('close 4003 terminates without reconnecting and 4001 re-acquires a fresh ticket at 1s', async () => {
    const { session: revoked, onInvalid } = await startSession()
    FakeWebSocket.instances[0].close(WS_CLOSE_REVOKED)
    expect(onInvalid).toHaveBeenCalledTimes(1)
    await vi.advanceTimersByTimeAsync(60_000)
    expect(FakeWebSocket.instances).toHaveLength(1)
    revoked.dispose()

    FakeWebSocket.instances = []
    vi.mocked(api.liveTicket)
      .mockResolvedValueOnce({ ticket: 'ticket-old', expires_in: 20 })
      .mockResolvedValueOnce({ ticket: 'ticket-fresh', expires_in: 20 })
    const { session: reauth } = await startSession()
    FakeWebSocket.instances[0].close(WS_CLOSE_UNAUTHORIZED)
    await vi.advanceTimersByTimeAsync(1_000)
    expect(FakeWebSocket.instances).toHaveLength(2)
    FakeWebSocket.instances[1].open()
    expect(FakeWebSocket.instances[1].sent).toEqual([JSON.stringify({ type: 'auth', ticket: 'ticket-fresh' })])
    reauth.dispose()
  })

  it.each([WS_CLOSE_SUPERSEDED, WS_CLOSE_POLICY_VIOLATION])(
    'close %i backs off >= 8s without a 1s reconnect storm',
    async (code) => {
      const { session } = await startSession()
      FakeWebSocket.instances[0].close(code)
      await vi.advanceTimersByTimeAsync(5_000)
      expect(FakeWebSocket.instances).toHaveLength(1)
      await vi.advanceTimersByTimeAsync(3_500)
      expect(FakeWebSocket.instances).toHaveLength(2)
      session.dispose()
    },
  )
})
