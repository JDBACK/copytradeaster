import { MiniAppResources, RESOURCE_TTL_MS, type ResourceKey } from './resources'

export const SETTINGS_PREFETCH_KEYS = [
  'risk', 'notifications', 'status', 'accountBuilder',
] as const satisfies readonly ResourceKey[]

export type SettingsPrefetchKey = (typeof SETTINGS_PREFETCH_KEYS)[number]

const MAX_SPECULATIVE_READS = 2

export class SettingsPrefetch {
  private active = false
  private queue: SettingsPrefetchKey[] = []
  private readonly running = new Map<SettingsPrefetchKey, Promise<unknown>>()
  private userTarget: SettingsPrefetchKey | null = null
  private readonly resources: MiniAppResources

  constructor(resources: MiniAppResources) {
    this.resources = resources
  }

  start(): void {
    if (this.active) return
    this.active = true
    this.queue = SETTINGS_PREFETCH_KEYS.filter(key => !this.running.has(key))
    this.pump()
  }

  stop(): void {
    this.active = false
    this.queue = []
    for (const key of [...this.running.keys()]) {
      if (key === this.userTarget) {
        if (this.resources.hasSubscribers(key)) {
          this.userTarget = null
        } else {
          // React runs Settings cleanup before the nested screen's subscription commits;
          // keep userTarget protected until the real subscriber is observable.
          queueMicrotask(() => {
            if (this.userTarget === key && this.resources.hasSubscribers(key)) this.userTarget = null
          })
        }
        continue
      }
      if (this.resources.cancelUnobservedRead(key, 'weak')) this.running.delete(key)
    }
  }

  prioritize(key: SettingsPrefetchKey): void {
    if (this.isFresh(key)) return
    this.userTarget = key
    const alreadyRunning = this.running.has(key)
    const index = this.queue.indexOf(key)
    if (index >= 0) this.queue.splice(index, 1)
    this.queue.unshift(key)
    if (!this.active) return

    if (this.running.size >= MAX_SPECULATIVE_READS) {
      for (const runningKey of [...this.running.keys()].reverse()) {
        if (runningKey !== key && this.resources.cancelUnobservedRead(runningKey, 'weak')) {
          this.running.delete(runningKey)
          break
        }
      }
    }
    if (!alreadyRunning) this.pump()
  }

  private pump(): void {
    while (this.active && this.running.size < MAX_SPECULATIVE_READS && this.queue.length > 0) {
      const key = this.queue.shift()
      if (!key || this.running.has(key) || this.isFresh(key)) continue
      const promise = this.resources.ensure(key, { strength: 'weak' })
      this.running.set(key, promise)
      void promise.then(() => this.settle(key, promise), () => this.settle(key, promise))
    }
  }

  private settle(key: SettingsPrefetchKey, promise: Promise<unknown>): void {
    if (this.running.get(key) !== promise) return
    this.running.delete(key)
    if (this.userTarget === key) this.userTarget = null
    const snapshot = this.resources.getSnapshot(key)
    if (this.active && !this.isFresh(key) && snapshot.error === null && !this.queue.includes(key)) {
      const order = SETTINGS_PREFETCH_KEYS.indexOf(key)
      const insertion = this.queue.findIndex(queued => SETTINGS_PREFETCH_KEYS.indexOf(queued) > order)
      if (insertion === -1) this.queue.push(key)
      else this.queue.splice(insertion, 0, key)
    }
    if (this.active) this.pump()
  }

  private isFresh(key: SettingsPrefetchKey): boolean {
    const snapshot = this.resources.getSnapshot(key)
    return snapshot.data !== null && !snapshot.stale && Date.now() - snapshot.receivedAt < RESOURCE_TTL_MS[key]
  }
}

export const createSettingsPrefetch = (resources: MiniAppResources): SettingsPrefetch =>
  new SettingsPrefetch(resources)
