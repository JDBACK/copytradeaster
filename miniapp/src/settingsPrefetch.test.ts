import { afterEach, describe, expect, it, vi } from 'vitest'
import { api } from './api'
import { MiniAppResources } from './resources'
import { SETTINGS_PREFETCH_KEYS, createSettingsPrefetch } from './settingsPrefetch'
import type { AccountBuilderDTO, NotificationSettingsDTO, RiskDTO, StatusDTO } from './types'
import {
  AUTH, deferred, flush, makeAccountBuilder, makeNotifications, makeRisk, makeStatus,
} from '../test/fixtures'

const spySettings = () => ({
  risk: vi.spyOn(api, 'risk').mockResolvedValue(makeRisk()),
  notifications: vi.spyOn(api, 'notifications').mockResolvedValue(makeNotifications()),
  status: vi.spyOn(api, 'status').mockResolvedValue(makeStatus()),
  accountBuilder: vi.spyOn(api, 'accountBuilder').mockResolvedValue(makeAccountBuilder()),
})

afterEach(() => vi.restoreAllMocks())

describe('SettingsPrefetch', () => {
  it('uses the fixed order and never runs more than two speculative reads', async () => {
    expect(SETTINGS_PREFETCH_KEYS).toEqual(['risk', 'notifications', 'status', 'accountBuilder'])
    const gates = {
      risk: deferred<RiskDTO>(),
      notifications: deferred<NotificationSettingsDTO>(),
      status: deferred<StatusDTO>(),
      accountBuilder: deferred<AccountBuilderDTO>(),
    }
    const started: string[] = []
    let active = 0
    let peak = 0
    const track = <T,>(key: string, p: Promise<T>) => {
      started.push(key)
      peak = Math.max(peak, ++active)
      void p.finally(() => { active -= 1 })
      return p
    }
    vi.spyOn(api, 'risk').mockImplementation(() => track('risk', gates.risk.promise))
    vi.spyOn(api, 'notifications').mockImplementation(() => track('notifications', gates.notifications.promise))
    const statusSpy = vi.spyOn(api, 'status').mockImplementation(() => track('status', gates.status.promise))
    const accountSpy = vi.spyOn(api, 'accountBuilder').mockImplementation(() => track('accountBuilder', gates.accountBuilder.promise))

    const prefetch = createSettingsPrefetch(new MiniAppResources(AUTH, 'scope-a'))
    prefetch.start()
    prefetch.start()
    expect(started).toEqual(['risk', 'notifications'])

    gates.risk.resolve(makeRisk())
    await flush()
    expect(started).toEqual(['risk', 'notifications', 'status'])

    gates.notifications.resolve(makeNotifications())
    await flush()
    expect(started).toEqual(['risk', 'notifications', 'status', 'accountBuilder'])
    expect(peak).toBe(2)
    expect(statusSpy).toHaveBeenCalledWith(AUTH, false, expect.any(Object))
    expect(accountSpy).toHaveBeenCalledWith(AUTH, false, expect.any(Object))

    gates.status.resolve(makeStatus())
    gates.accountBuilder.resolve(makeAccountBuilder())
    await flush()
  })

  it('stop discards queued tail and releases already-started unobserved prefetch flights', async () => {
    const riskGate = deferred<RiskDTO>()
    const notifGate = deferred<NotificationSettingsDTO>()
    let riskSignal: AbortSignal | undefined
    let notifSignal: AbortSignal | undefined
    const spies = spySettings()
    spies.risk.mockImplementation((_a, o) => { riskSignal = o?.signal; return riskGate.promise })
    spies.notifications.mockImplementation((_a, o) => { notifSignal = o?.signal; return notifGate.promise })

    const prefetch = createSettingsPrefetch(new MiniAppResources(AUTH, 'scope-a'))
    prefetch.start()
    prefetch.stop()

    expect(riskSignal?.aborted).toBe(true)
    expect(notifSignal?.aborted).toBe(true)
    riskGate.resolve(makeRisk())
    notifGate.resolve(makeNotifications())
    await flush()
    expect(spies.status).not.toHaveBeenCalled()
    expect(spies.accountBuilder).not.toHaveBeenCalled()
  })

  it('stop never aborts a running weak flight once a real consumer subscribed', async () => {
    const resources = new MiniAppResources(AUTH, 'scope-consumer')
    const riskGate = deferred<RiskDTO>()
    let riskSignal: AbortSignal | undefined
    spySettings().risk.mockImplementation((_a, o) => { riskSignal = o?.signal; return riskGate.promise })
    const unsubscribe = resources.subscribe('risk', () => {})

    const prefetch = createSettingsPrefetch(resources)
    prefetch.start()
    prefetch.stop()
    expect(riskSignal?.aborted).toBe(false)
    riskGate.resolve(makeRisk())
    await flush()
    unsubscribe()
  })

  it('prioritize replaces unobserved speculative tail so the user target starts without a third slot', async () => {
    const riskGate = deferred<RiskDTO>()
    const notifGate = deferred<NotificationSettingsDTO>()
    const accountGate = deferred<AccountBuilderDTO>()
    const started: string[] = []
    vi.spyOn(api, 'risk').mockImplementation(() => { started.push('risk'); return riskGate.promise })
    vi.spyOn(api, 'notifications').mockImplementation(() => { started.push('notifications'); return notifGate.promise })
    vi.spyOn(api, 'status').mockImplementation(() => { started.push('status'); return Promise.resolve(makeStatus()) })
    vi.spyOn(api, 'accountBuilder').mockImplementation(() => { started.push('accountBuilder'); return accountGate.promise })

    const prefetch = createSettingsPrefetch(new MiniAppResources(AUTH, 'scope-a'))
    prefetch.start()
    prefetch.prioritize('accountBuilder')
    expect(started).toEqual(['risk', 'notifications', 'accountBuilder'])

    riskGate.resolve(makeRisk())
    await flush()
    expect(started).toEqual(['risk', 'notifications', 'accountBuilder', 'status'])
    notifGate.resolve(makeNotifications())
    accountGate.resolve(makeAccountBuilder())
    await flush()
  })

  it('prioritize joins running work and skips a fresh resource without duplicate reads', async () => {
    const riskGate = deferred<RiskDTO>()
    const spies = spySettings()
    spies.risk.mockReturnValue(riskGate.promise)

    const prefetch = createSettingsPrefetch(new MiniAppResources(AUTH, 'scope-a'))
    prefetch.start()
    prefetch.prioritize('risk')
    prefetch.prioritize('risk')
    expect(spies.risk).toHaveBeenCalledTimes(1)

    riskGate.resolve(makeRisk())
    await flush()
    prefetch.prioritize('risk')
    expect(spies.risk).toHaveBeenCalledTimes(1)
    await flush()
    expect(spies.notifications).toHaveBeenCalledTimes(1)
  })

  it('demotes a user target after the route-transition stop so a later leave can cancel it', async () => {
    const resources = new MiniAppResources(AUTH, 'scope-target-demotion')
    const riskGate = deferred<RiskDTO>()
    let riskSignal: AbortSignal | undefined
    const spies = spySettings()
    spies.risk.mockImplementation((_a, o) => { riskSignal = o?.signal; return riskGate.promise })
    spies.notifications.mockReturnValue(new Promise(() => {}))

    const prefetch = createSettingsPrefetch(resources)
    prefetch.start()
    prefetch.prioritize('risk')
    prefetch.stop()
    expect(riskSignal?.aborted).toBe(false)

    const unsubscribe = resources.subscribe('risk', () => {})
    await flush()
    unsubscribe()
    await flush()

    prefetch.start()
    prefetch.stop()
    expect(riskSignal?.aborted).toBe(true)
    riskGate.resolve(makeRisk())
    await flush()
  })

  it('prioritizing an already-running Status weak flight yields the other speculative slot', async () => {
    const riskGate = deferred<RiskDTO>()
    const notifGate = deferred<NotificationSettingsDTO>()
    const statusGate = deferred<StatusDTO>()
    let notifSignal: AbortSignal | undefined
    let statusSignal: AbortSignal | undefined
    const spies = spySettings()
    spies.risk.mockReturnValue(riskGate.promise)
    spies.notifications.mockImplementation((_a, o) => { notifSignal = o?.signal; return notifGate.promise })
    spies.status.mockImplementation((_a, _r, o) => { statusSignal = o?.signal; return statusGate.promise })

    const prefetch = createSettingsPrefetch(new MiniAppResources(AUTH, 'scope-status-priority'))
    prefetch.start()
    riskGate.resolve(makeRisk())
    await flush()
    expect(statusSignal?.aborted).toBe(false)
    expect(notifSignal?.aborted).toBe(false)

    prefetch.prioritize('status')
    expect(statusSignal?.aborted).toBe(false)
    expect(notifSignal?.aborted).toBe(true)

    statusGate.resolve(makeStatus())
    notifGate.resolve(makeNotifications())
    await flush()
  })

  it('rewarms a target canceled by last-consumer Back during the same visible Settings pass', async () => {
    const resources = new MiniAppResources(AUTH, 'scope-back-rewarm')
    let riskCalls = 0
    const secondRisk = deferred<RiskDTO>()
    const notifGate = deferred<NotificationSettingsDTO>()
    const spies = spySettings()
    spies.risk.mockImplementation((_a, o) => {
      riskCalls += 1
      if (riskCalls === 2) return secondRisk.promise
      return new Promise<RiskDTO>((_r, reject) => {
        o?.signal?.addEventListener('abort', () => reject(new Error('aborted')), { once: true })
      })
    })
    spies.notifications.mockReturnValue(notifGate.promise)

    const prefetch = createSettingsPrefetch(resources)
    prefetch.start()
    prefetch.prioritize('risk')
    prefetch.stop()
    const unsubscribe = resources.subscribe('risk', () => {})
    await flush()

    prefetch.start()
    unsubscribe()
    await flush()
    expect(riskCalls).toBe(2)

    secondRisk.resolve(makeRisk())
    notifGate.resolve(makeNotifications())
    await flush()
  })
})
