import { api, ApiError, isAuthError, isRecord, type AuthContext } from './api'

export type LiveHealth = 'connecting' | 'live' | 'reconnecting' | 'stale'
export interface LiveSnapshot { health: LiveHealth; revision: number; lastUpdatedAt: number; retrying: boolean }
export interface LiveUpdate { resources: readonly string[]; revision: number; source?: string; capturedAt?: string }
export const railSpeaks = (snapshot: LiveSnapshot, hasData: boolean): boolean => snapshot.health === 'stale' && hasData

const STALE_AFTER_MS = 12_000
const RECONNECT_MAX_MS = 15_000
const HEARTBEAT_TIMEOUT_MS = 30_000
const CONNECTING_NOTICE_MS = 2_500

export const WS_CLOSE_POLICY_VIOLATION = 1008
export const WS_CLOSE_UNAUTHORIZED = 4001
export const WS_CLOSE_REVOKED = 4003
export const WS_CLOSE_SUPERSEDED = 4009

const FULL_RECONCILE_RESOURCES = [
  'dashboard', 'positions', 'risk', 'riskPreview', 'notifications', 'status', 'accountBuilder', 'history',
] as const
const ALL_TIMERS: readonly TimerName[] = ['reconnect', 'notice', 'stale', 'heartbeat']
type TimerName = 'reconnect' | 'notice' | 'stale' | 'heartbeat'

export const isTerminalScopeError = (error: ApiError): boolean =>
  error.status === 403 || error.code === 'live_scope_unavailable' || error.code === 'not_authorized' || error.code === 'forbidden'

export class MiniAppLiveSession {
  private readonly auth: AuthContext
  private readonly onUpdate: (event: LiveUpdate) => void
  private readonly onInvalidSession: (error: ApiError) => void
  private readonly listeners = new Set<() => void>()
  private readonly timers: Record<TimerName, ReturnType<typeof setTimeout> | null> = {
    reconnect: null, notice: null, stale: null, heartbeat: null,
  }
  private socket: WebSocket | null = null
  private ticketAbort: AbortController | null = null
  private lifecycleAbort: AbortController | null = null
  private disposed = false
  private terminated = false
  private generation = 0
  private reconnectAttempt = 0
  private established = false
  private epoch: string | null = null
  private snapshot: LiveSnapshot = { health: 'connecting', revision: 0, lastUpdatedAt: 0, retrying: false }

  constructor(auth: AuthContext, onUpdate: (e: LiveUpdate) => void, onInvalidSession: (e: ApiError) => void) {
    this.auth = auth
    this.onUpdate = onUpdate
    this.onInvalidSession = onInvalidSession
  }

  getSnapshot = (): LiveSnapshot => this.snapshot
  subscribe = (listener: () => void): (() => void) => {
    this.listeners.add(listener)
    return () => this.listeners.delete(listener)
  }

  start(): void {
    if (this.inactive() || this.socket || this.ticketAbort) return
    this.attachLifecycle()
    void this.connect()
  }

  retryNow(): void {
    if (this.inactive()) return
    this.stopConnection(['reconnect', 'stale', 'heartbeat'], true)
    this.reconnectAttempt = 0
    this.publish({ health: 'connecting', retrying: true })
    void this.connect()
  }

  dispose(): void {
    if (this.disposed) return
    this.disposed = this.terminated = true
    this.detachLifecycle()
    this.stopConnection(ALL_TIMERS, true)
    this.listeners.clear()
  }

  private inactive = () => this.disposed || this.terminated

  private terminate(error: ApiError): void {
    this.terminated = true
    this.detachLifecycle()
    this.stopConnection(ALL_TIMERS, false)
    this.publish({ health: 'stale', retrying: false })
    this.onInvalidSession(error)
  }

  private stopConnection(names: readonly TimerName[], closeSocket: boolean): void {
    this.generation += 1
    this.clearTimers(...names)
    this.ticketAbort?.abort()
    this.ticketAbort = null
    if (closeSocket) this.socket?.close()
    this.socket = null
  }

  private clearTimers(...names: TimerName[]): void {
    for (const name of names) {
      if (this.timers[name]) clearTimeout(this.timers[name]!)
      this.timers[name] = null
    }
  }

  private async connect(): Promise<void> {
    if (this.inactive() || typeof WebSocket === 'undefined') return
    const gen = ++this.generation
    const controller = new AbortController()
    this.ticketAbort = controller
    this.publish({ health: this.reconnectHealth(), retrying: this.reconnectAttempt > 0 })
    this.armStaleTimer()
    try {
      const grant = await api.liveTicket(this.auth, { timeoutMs: 8_000, signal: controller.signal })
      if (this.inactive() || gen !== this.generation) return
      // SEC-06: never put the single-use ticket in URL query params; authenticate on first frame.
      const url = new URL('/miniapp/api/live', window.location.href)
      url.protocol = url.protocol === 'https:' ? 'wss:' : 'ws:'
      const socket = new WebSocket(url.toString())
      this.socket = socket
      this.armHeartbeatTimer(gen)
      socket.onopen = () => {
        if (this.inactive() || gen !== this.generation || this.socket !== socket) return
        try { socket.send(JSON.stringify({ type: 'auth', ticket: grant.ticket })) } catch { socket.close() }
      }
      socket.onmessage = (m) => this.onMessage(gen, m.data)
      socket.onerror = () => socket.close()
      socket.onclose = (e) => this.onClose(gen, e?.code)
    } catch (error) {
      if (this.inactive() || gen !== this.generation) return
      if (error instanceof ApiError && (isAuthError(error) || isTerminalScopeError(error))) {
        this.terminate(error)
        return
      }
      this.scheduleReconnect()
    } finally {
      if (gen === this.generation) this.ticketAbort = null
    }
  }

  private onMessage(gen: number, raw: unknown): void {
    if (this.inactive() || gen !== this.generation || typeof raw !== 'string') return
    let value: unknown
    try { value = JSON.parse(raw) } catch { return }
    if (!isRecord(value) || typeof value.revision !== 'number' || !Number.isFinite(value.revision)) return
    this.armHeartbeatTimer(gen)
    if (value.type === 'heartbeat') return
    const revision = value.revision
    const epoch = typeof value.epoch === 'string' && value.epoch ? value.epoch : null
    const epochChanged = epoch !== null && this.epoch !== null && epoch !== this.epoch
    if (epoch !== null) this.epoch = epoch
    if (!epochChanged && (revision < this.snapshot.revision || (revision === this.snapshot.revision && value.type !== 'hello'))) return

    // P0-FE-HELLO: gate revisionGap on established so initial hello>=2 sets baseline without extra wave.
    const prevRev = epochChanged ? -1 : this.snapshot.revision
    const revisionGap = epochChanged || (this.established && revision > prevRev + 1)
    const reconnectGap = value.type === 'hello' && this.established && (epochChanged || revision > prevRev)
    const h = value.health
    const nextHealth: LiveHealth | null = h === 'live' || h === 'connecting' || h === 'reconnecting' ? h : null
    const updatedAt = typeof value.updated_at === 'string' ? Date.parse(value.updated_at) : Number.NaN
    this.reconnectAttempt = 0
    this.clearTimers('reconnect', 'notice')
    if (nextHealth === 'live') this.clearTimers('stale')
    else if (nextHealth) this.armStaleTimer()
    this.publish({
      revision,
      retrying: false,
      ...(Number.isFinite(updatedAt) ? { lastUpdatedAt: updatedAt } : {}),
      ...(nextHealth ? { health: nextHealth } : {}),
    })
    if (value.type === 'hello') this.established = true
    if (revisionGap || reconnectGap) {
      this.onUpdate({ resources: FULL_RECONCILE_RESOURCES, revision })
    } else if (value.type === 'update' && Array.isArray(value.resources) && value.resources.every((x) => typeof x === 'string')) {
      this.onUpdate({
        resources: value.resources,
        revision,
        ...(typeof value.source === 'string' ? { source: value.source } : {}),
        ...(typeof value.captured_at === 'string' ? { capturedAt: value.captured_at } : {}),
      })
    }
  }

  private onClose(gen: number, code?: number): void {
    if (this.inactive() || gen !== this.generation) return
    this.socket = null
    this.clearTimers('heartbeat')
    if (code === WS_CLOSE_REVOKED) {
      this.terminate(new ApiError(403, 'not_authorized', 'Доступ отозван или аккаунт отключён.'))
      return
    }
    if (code === WS_CLOSE_SUPERSEDED || code === WS_CLOSE_POLICY_VIOLATION) {
      this.reconnectAttempt = Math.max(this.reconnectAttempt, 3)
    }
    this.scheduleReconnect()
  }

  private scheduleReconnect(): void {
    if (this.inactive() || this.timers.reconnect) return
    this.armReconnectNotice()
    this.armStaleTimer()
    const delay = Math.min(1_000 * 2 ** this.reconnectAttempt++, RECONNECT_MAX_MS)
    this.timers.reconnect = setTimeout(() => { this.timers.reconnect = null; void this.connect() }, delay)
  }

  private armReconnectNotice(): void {
    if (this.timers.notice || this.inactive()) return
    this.timers.notice = setTimeout(() => {
      this.timers.notice = null
      if (!this.inactive() && this.snapshot.health !== 'live' && this.snapshot.health !== 'stale') {
        this.publish({ health: this.reconnectHealth(), retrying: true })
      }
    }, CONNECTING_NOTICE_MS)
  }

  private armStaleTimer(): void {
    if (this.timers.stale || this.inactive() || this.snapshot.health === 'stale') return
    this.timers.stale = setTimeout(() => {
      this.timers.stale = null
      if (!this.inactive() && this.snapshot.health !== 'live') this.publish({ health: 'stale', retrying: true })
    }, STALE_AFTER_MS)
  }

  private armHeartbeatTimer(gen: number): void {
    this.clearTimers('heartbeat')
    if (this.inactive() || (typeof document !== 'undefined' && document.visibilityState === 'hidden')) return
    this.timers.heartbeat = setTimeout(() => {
      this.timers.heartbeat = null
      if (this.inactive() || gen !== this.generation) return
      this.publish({ health: 'stale', retrying: true })
      this.socket?.close()
    }, HEARTBEAT_TIMEOUT_MS)
  }

  private reconnectHealth = (): LiveHealth =>
    this.snapshot.health === 'stale' ? 'stale' : this.snapshot.lastUpdatedAt ? 'reconnecting' : 'connecting'

  private readonly handleForeground = (): void => {
    if (this.inactive() || typeof document === 'undefined' || document.visibilityState !== 'visible') return
    if (this.socket) this.armHeartbeatTimer(this.generation)
    else if (!this.ticketAbort) this.retryNow()
  }

  private readonly handleVisibility = (): void => {
    if (typeof document !== 'undefined' && document.visibilityState === 'hidden') this.clearTimers('heartbeat')
    else this.handleForeground()
  }

  private attachLifecycle(): void {
    if (this.lifecycleAbort || typeof window === 'undefined' || typeof document === 'undefined') return
    const ac = new AbortController()
    this.lifecycleAbort = ac
    window.addEventListener('focus', this.handleForeground, { signal: ac.signal })
    document.addEventListener('visibilitychange', this.handleVisibility, { signal: ac.signal })
  }

  private detachLifecycle(): void {
    this.lifecycleAbort?.abort()
    this.lifecycleAbort = null
  }

  private publish(patch: Partial<LiveSnapshot>): void {
    this.snapshot = { ...this.snapshot, ...patch }
    for (const listener of this.listeners) listener()
  }
}
