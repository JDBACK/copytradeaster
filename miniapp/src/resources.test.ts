import { afterEach, describe, expect, it, vi } from 'vitest'
import { api, ApiError } from './api'
import { MiniAppResources } from './resources'
import type { DashboardDTO, PositionPageDTO } from './types'
import { applyLiveUpdate, AUTH, deferred, flush, makeDashboard, makePositionPage } from '../test/fixtures'

const page = (count: number) =>
  makePositionPage({ count, snapshot_captured_at: `2026-09-07T12:00:0${count}+00:00` })

afterEach(() => vi.restoreAllMocks())

describe('MiniAppResources live quote cadence', () => {
  it('publishes a quote-raced read without starving it while still fencing state boundaries', async () => {
    const r = new MiniAppResources(AUTH, 'quote-cadence')
    const gate = deferred<PositionPageDTO>()
    const spy = vi.spyOn(api, 'positions').mockReturnValue(gate.promise)
    const read = r.ensure('positions', { strength: 'weak', maxAgeMs: 0, force: true })
    applyLiveUpdate(r, { resources: ['positions'], revision: 1, source: 'mark-price' })
    gate.resolve(page(7))
    await read
    await flush()
    expect(r.getSnapshot('positions')).toMatchObject({ data: { count: 7 }, stale: true })
    expect(spy).toHaveBeenCalledTimes(1)

    const followUp = deferred<PositionPageDTO>()
    spy.mockReturnValueOnce(followUp.promise)
    const nextRead = r.ensure('positions', { strength: 'weak' })
    expect(spy).toHaveBeenCalledTimes(2)
    followUp.resolve(page(8))
    await nextRead
    await flush()
    expect(r.getSnapshot('positions')).toMatchObject({ data: { count: 8 }, stale: false })

    const r2 = new MiniAppResources(AUTH, 'state-fence')
    const g2 = deferred<PositionPageDTO>()
    spy.mockReturnValueOnce(g2.promise)
    const read2 = r2.ensure('positions', { strength: 'weak', maxAgeMs: 0, force: true })
    applyLiveUpdate(r2, { resources: ['positions'], revision: 1, source: 'rest' })
    g2.resolve(page(9))
    await read2
    await flush()
    expect(r2.getSnapshot('positions')).toMatchObject({ data: null, stale: true })
  })

  it('pullRefresh does not let strong dashboard self-fence a concurrent strong positions read', async () => {
    const r = new MiniAppResources(AUTH, 'pull-concurrent')
    const unsubDash = r.subscribe('dashboard', () => {})
    const unsubPos = r.subscribe('positions', () => {})
    const dashGate = deferred<DashboardDTO>()
    const posGate = deferred<PositionPageDTO>()
    const dashSpy = vi.spyOn(api, 'dashboard').mockReturnValue(dashGate.promise)
    const posSpy = vi.spyOn(api, 'positions').mockReturnValue(posGate.promise)

    const pull = r.pullRefresh()
    dashGate.resolve(makeDashboard({ copy_state: 'active' }))
    await flush()
    posGate.resolve(page(3))
    await pull
    await flush()

    expect(dashSpy).toHaveBeenCalledTimes(1)
    expect(posSpy).toHaveBeenCalledTimes(1)
    expect(r.getSnapshot('positions')).toMatchObject({ data: { count: 3 }, stale: false })
    unsubDash()
    unsubPos()
  })
})

describe('MiniAppResources read generations', () => {
  it('separates weak-then-strong flights while letting weak join an active strong flight', async () => {
    const weakGate = deferred<PositionPageDTO>()
    const strongGate = deferred<PositionPageDTO>()
    const positions = vi.spyOn(api, 'positions').mockReturnValueOnce(weakGate.promise).mockReturnValueOnce(strongGate.promise)
    const r = new MiniAppResources(AUTH, 'scope-a')

    const weak = r.ensure('positions', { strength: 'weak', force: true })
    const strong = r.ensure('positions', { strength: 'strong', force: true })
    expect(strong).not.toBe(weak)
    expect(positions.mock.calls.map((c) => c[1])).toEqual([false, true])

    strongGate.resolve(page(2))
    await strong
    expect(r.getSnapshot('positions')).toMatchObject({ data: { count: 2 }, strength: 'strong' })
    weakGate.resolve(page(1))
    await weak
    await flush()
    expect(r.getSnapshot('positions')).toMatchObject({ data: { count: 2 }, strength: 'strong' })

    const g = deferred<PositionPageDTO>()
    positions.mockReturnValueOnce(g.promise)
    const r2 = new MiniAppResources(AUTH, 'scope-b')
    const s2 = r2.ensure('positions', { strength: 'strong', force: true })
    expect(r2.ensure('positions', { strength: 'weak', force: true })).toBe(s2)
    g.resolve(page(2))
    await s2
  })

  it('accepts older weak result when newer strong flight fails and fences pre-mutation reads', async () => {
    const weakGate = deferred<PositionPageDTO>()
    const strongGate = deferred<PositionPageDTO>()
    vi.spyOn(api, 'positions').mockReturnValueOnce(weakGate.promise).mockReturnValueOnce(strongGate.promise)
    const r = new MiniAppResources(AUTH, 'scope-a')

    const weak = r.ensure('positions', { strength: 'weak', force: true })
    const strong = r.ensure('positions', { strength: 'strong', force: true })
    strongGate.reject(new ApiError(503, 'network_error', 'down'))
    await expect(strong).rejects.toMatchObject({ code: 'network_error' })
    weakGate.resolve(page(1))
    await weak
    await flush()
    expect(r.getSnapshot('positions')).toMatchObject({ data: { count: 1 }, strength: 'weak', error: null, stale: false })

    const g = deferred<PositionPageDTO>()
    vi.spyOn(api, 'positions').mockReturnValue(g.promise)
    const r2 = new MiniAppResources(AUTH, 'scope-confirm')
    const pending = r2.ensure('positions', { strength: 'weak', force: true })
    r2.publishConfirmed('positions', page(9))
    g.resolve(page(1))
    await pending
    await flush()
    expect(r2.getSnapshot('positions')).toMatchObject({ data: { count: 9 }, strength: 'strong', stale: false })
  })

  it('keeps invalidation during a flight stale and joins one follow-up; refreshCurrent retries fenced once', async () => {
    const g1 = deferred<PositionPageDTO>()
    const g2 = deferred<PositionPageDTO>()
    const spy = vi.spyOn(api, 'positions').mockReturnValueOnce(g1.promise).mockReturnValueOnce(g2.promise)
    const r = new MiniAppResources(AUTH, 'scope-inv')

    const first = r.ensure('positions', { strength: 'weak', force: true })
    r.invalidate(['positions'])
    g1.resolve(page(1))
    await first
    await flush()
    expect(r.getSnapshot('positions')).toMatchObject({ data: null, stale: true })

    const retryA = r.ensure('positions', { strength: 'weak' })
    expect(r.ensure('positions', { strength: 'weak' })).toBe(retryA)
    g2.resolve(page(2))
    await retryA
    await flush()
    expect(r.getSnapshot('positions')).toMatchObject({ data: { count: 2 }, stale: false })
    expect(spy).toHaveBeenCalledTimes(2)

    const oldGate = deferred<PositionPageDTO>()
    const curGate = deferred<PositionPageDTO>()
    spy.mockReset().mockReturnValueOnce(oldGate.promise).mockReturnValueOnce(curGate.promise)
    const r2 = new MiniAppResources(AUTH, 'scope-cur')
    const old = r2.refresh('positions', 'strong')
    r2.invalidate(['positions'])
    const current = r2.refreshCurrent('positions', 'strong')
    expect(spy).toHaveBeenCalledTimes(1)
    oldGate.resolve(page(1))
    await old
    await flush()
    expect(spy).toHaveBeenCalledTimes(2)
    curGate.resolve(page(2))
    await expect(current).resolves.toMatchObject({ count: 2 })
    expect(r2.getSnapshot('positions')).toMatchObject({ data: { count: 2 }, stale: false })
  })

  it('refreshCurrent follows a rejected fenced flight once but never retries a current failure', async () => {
    const oldGate = deferred<PositionPageDTO>()
    const followupGate = deferred<PositionPageDTO>()
    const spy = vi.spyOn(api, 'positions').mockReturnValueOnce(oldGate.promise).mockReturnValueOnce(followupGate.promise)
    const r = new MiniAppResources(AUTH, 'scope-fenced-reject')

    const old = r.refresh('positions', 'strong')
    r.invalidate(['positions'])
    const current = r.refreshCurrent('positions', 'strong')
    oldGate.reject(new ApiError(0, 'network_error', 'obsolete'))
    await expect(old).rejects.toMatchObject({ code: 'network_error' })
    await flush()
    expect(spy).toHaveBeenCalledTimes(2)
    expect(r.getSnapshot('positions')).toMatchObject({ error: null, stale: true })

    followupGate.resolve(page(2))
    await expect(current).resolves.toMatchObject({ count: 2 })

    const failure = new ApiError(0, 'network_error', 'current')
    spy.mockRejectedValueOnce(failure)
    await expect(r.refreshCurrent('positions', 'strong')).rejects.toBe(failure)
    await flush()
    expect(spy).toHaveBeenCalledTimes(3)
    expect(r.getSnapshot('positions').error).toBe('network_error')
  })

  it('dispose aborts flights and fences late results across 50 scope replacements', async () => {
    const gates: ReturnType<typeof deferred<PositionPageDTO>>[] = []
    const signals: AbortSignal[] = []
    vi.spyOn(api, 'positions').mockImplementation((_a, _r, o) => {
      const gate = deferred<PositionPageDTO>()
      gates.push(gate)
      if (o?.signal) signals.push(o.signal)
      return gate.promise
    })

    const owners: MiniAppResources[] = []
    const pending: Promise<PositionPageDTO>[] = []
    for (let i = 0; i < 50; i += 1) {
      const owner = new MiniAppResources(AUTH, `scope-${i}`)
      owners.push(owner)
      pending.push(owner.ensure('positions', { strength: 'weak', force: true }))
      expect(signals[i]?.aborted).toBe(false)
      owner.dispose()
      expect(signals[i]?.aborted).toBe(true)
    }

    gates.forEach((g, idx) => g.resolve(page(idx + 1)))
    await Promise.all(pending)
    await flush()
    for (const owner of owners) {
      expect(owner.getSnapshot('positions')).toMatchObject({ data: null, stale: true, inflight: false })
    }
    await expect(owners[0].ensure('positions')).rejects.toMatchObject({ code: 'aborted' })
  })
})

describe('MiniAppResources mutation locks & scope truth', () => {
  it('enforces exclusive locks, retains unknown outcomes, and fences stale release closures', () => {
    const r = new MiniAppResources(AUTH, 'scope-locks')
    const first = r.acquireMutation('pause-resume')
    expect(first).not.toBeNull()
    expect(r.mutationLocked('pause-resume')).toBe(true)
    expect(r.acquireMutation('pause-resume')).toBeNull()
    expect(r.resolveUnknownMutation('pause-resume')).toBe(false)
    expect(r.mutationState('pause-resume')).toBe('active')

    expect(r.markMutationUnknown('pause-resume', 'pause')).toBe(true)
    expect(r.mutationState('pause-resume')).toBe('unknown')
    expect(r.mutationUnknownReason('pause-resume')).toBe('pause')
    first?.()
    expect(r.mutationState('pause-resume')).toBe('unknown')

    expect(r.resolveUnknownMutation('pause-resume')).toBe(true)
    expect(r.mutationState('pause-resume')).toBeNull()
    const second = r.acquireMutation('pause-resume')
    first?.()
    expect(r.mutationState('pause-resume')).toBe('active')
    second?.()
    expect(r.mutationState('pause-resume')).toBeNull()
  })

  it('reports 401/invalid_session once as hard boundary and marks cached data stale during refresh', async () => {
    const invalid1 = vi.fn()
    const r1 = new MiniAppResources(AUTH, 'scope-direct-auth', invalid1)
    expect(r1.handleInvalidSessionError(new ApiError(401, 'unauthorized', 'expired'))).toBe(true)
    expect(r1.handleInvalidSessionError(new ApiError(500, 'invalid_session', 'expired'))).toBe(true)
    expect(invalid1).toHaveBeenCalledTimes(1)

    vi.spyOn(api, 'positions').mockRejectedValueOnce(new ApiError(401, 'invalid_session', 'expired'))
    const invalid2 = vi.fn()
    const r2 = new MiniAppResources(AUTH, 'scope-auth', invalid2)
    await expect(r2.ensure('positions', { strength: 'weak', force: true }))
      .rejects.toMatchObject({ status: 401, code: 'invalid_session' })
    await flush()
    expect(invalid2).toHaveBeenCalledTimes(1)
    await expect(r2.ensure('positions')).rejects.toMatchObject({ code: 'aborted' })

    const gate = deferred<PositionPageDTO>()
    vi.spyOn(api, 'positions').mockReturnValue(gate.promise)
    const r3 = new MiniAppResources(AUTH, 'scope-refresh-stale')
    r3.publishConfirmed('positions', page(1))
    const pending = r3.refresh('positions', 'strong')
    expect(r3.getSnapshot('positions')).toMatchObject({ data: { count: 1 }, stale: true, inflight: true })
    gate.resolve(page(2))
    await pending
    expect(r3.getSnapshot('positions')).toMatchObject({ data: { count: 2 }, stale: false })
  })
})
