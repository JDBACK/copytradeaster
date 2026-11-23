import { api, ApiError, type AuthContext } from './api'

export type LiveHealth = 'connecting' | 'live' | 'reconnecting' | 'stale'

export interface LiveSnapshot {
  health: LiveHealth
  revision: number
  lastUpdatedAt: number
  retrying: boolean
}

/** Does the shell rail already speak for this failure?
 *
 * The rail is the single voice for a transport outage; screens keep their last
 * good data on screen and would otherwise repeat the same failure as a red box
 * ("Нет связи — проверьте интернет"), which reads as two different problems and
 * blames the user's connection for our own restarts. Suppression applies only
 * while data is on screen: with nothing to show, the box is the only honest
 * explanation and stays.
 */
export function railSpeaks(snapshot: LiveSnapshot, hasData: boolean): boolean {
  return snapshot.health === 'stale' && hasData
}

export interface LiveUpdate {
  resources: readonly string[]
  revision: number
  /** Snapshot publications carry their origin so a matching strong HTTP
   * response can prove that it causally covers its own live invalidation. */
  source?: string
  capturedAt?: string
}

const STALE_AFTER_MS = 12_000
const RECONNECT_MAX_MS = 15_000
const HEARTBEAT_TIMEOUT_MS = 30_000
/** Grace before a dropped socket becomes visible in the rail. Reconnects
 * routinely succeed in milliseconds; flashing "reconnecting" for a blip the
 * user never needed to know about is noise, not information. */
const CONNECTING_NOTICE_MS = 2_500

/** Locked Seam D WebSocket close codes (SEC-06). */
export const WS_CLOSE_POLICY_VIOLATION = 1008
export const WS_CLOSE_UNAUTHORIZED = 4001
export const WS_CLOSE_REVOKED = 4003
export const WS_CLOSE_SUPERSEDED = 4009

const FULL_RECONCILE_RESOURCES = [
  'dashboard',
  'positions',
  'risk',
  'riskPreview',
  'notifications',
  'status',
  'accountBuilder',
  'history',
] as const

function isRecord(value: unknown): value is Record<string, unknown> {
  return value !== null && typeof value === 'object' && !Array.isArray(value)
}

function isTerminalScopeError(error: ApiError): boolean {
  return (
    error.status === 403 ||
    error.code === 'live_scope_unavailable' ||
    error.code === 'not_authorized' ||
    error.code === 'forbidden'
  )
}

export class MiniAppLiveSession {
  private readonly auth: AuthContext
  private readonly onUpdate: (event: LiveUpdate) => void
  private readonly onInvalidSession: (error: ApiError) => void
  private readonly listeners = new Set<() => void>()
  private socket: WebSocket | null = null
  private ticketAbort: AbortController | null = null
  private reconnectTimer: ReturnType<typeof setTimeout> | null = null
  private reconnectNoticeTimer: ReturnType<typeof setTimeout> | null = null
  private staleTimer: ReturnType<typeof setTimeout> | null = null
  private heartbeatTimer: ReturnType<typeof setTimeout> | null = null
  private lifecycleAttached = false
  private disposed = false
  private terminated = false
  private generation = 0
  private reconnectAttempt = 0
  private established = false
  /** Server-process epoch. A change means the backend restarted and its
   * revision counter restarted too, so the watermark must be re-baselined
   * instead of rejecting every new event as out-of-order. */
  private epoch: string | null = null
  private snapshot: LiveSnapshot = {
    health: 'connecting',
    revision: 0,
    lastUpdatedAt: 0,
    retrying: false,
  }

  constructor(
    auth: AuthContext,
    onUpdate: (event: LiveUpdate) => void,
    onInvalidSession: (error: ApiError) => void,
  ) {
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
    if (this.disposed || this.terminated || this.socket || this.ticketAbort) return
    this.attachLifecycle()
    void this.connect()
  }

  retryNow(): void {
    if (this.disposed || this.terminated) return
    this.clearReconnectTimer()
    this.clearStaleTimer()
    this.clearHeartbeatTimer()
    // Fence callbacks from the connection being replaced. Otherwise an old
    // onclose can schedule a second reconnect and later create a duplicate WS.
    this.generation += 1
    this.ticketAbort?.abort()
    this.ticketAbort = null
    this.socket?.close()
    this.socket = null
    this.reconnectAttempt = 0
    this.publish({ health: 'connecting', retrying: true })
    void this.connect()
  }

  dispose(): void {
    if (this.disposed) return
    this.disposed = true
    this.terminated = true
    this.generation += 1
    this.clearReconnectTimer()
    this.clearReconnectNotice()
    this.clearStaleTimer()
    this.clearHeartbeatTimer()
    this.detachLifecycle()
    this.ticketAbort?.abort()
    this.ticketAbort = null
    this.socket?.close()
    this.socket = null
    this.listeners.clear()
  }

  private terminate(error: ApiError): void {
    this.terminated = true
    this.generation += 1
    this.clearReconnectTimer()
    this.clearReconnectNotice()
    this.clearStaleTimer()
    this.clearHeartbeatTimer()
    this.detachLifecycle()
    this.ticketAbort?.abort()
    this.ticketAbort = null
    this.socket = null
    this.publish({ health: 'stale', retrying: false })
    this.onInvalidSession(error)
  }

  private async connect(): Promise<void> {
    if (this.disposed || this.terminated || typeof WebSocket === 'undefined') return
    const generation = ++this.generation
    const controller = new AbortController()
    this.ticketAbort = controller
    this.publish({
      health: this.automaticReconnectHealth(),
      retrying: this.reconnectAttempt > 0,
    })
    this.armStaleTimer()
    try {
      const grant = await api.liveTicket(this.auth, { timeoutMs: 8_000, signal: controller.signal })
      if (this.disposed || this.terminated || generation !== this.generation) return
      // SEC-06 / Seam D: never place the single-use ticket in the URL query string.
      // Authenticate immediately on socket open via first-frame JSON auth payload.
      const socket = new WebSocket(this.socketUrl())
      this.socket = socket
      this.armHeartbeatTimer(generation)
      socket.onopen = () => {
        if (this.disposed || this.terminated || generation !== this.generation || this.socket !== socket) {
          return
        }
        try {
          socket.send(JSON.stringify({ type: 'auth', ticket: grant.ticket }))
        } catch {
          socket.close()
        }
      }
      socket.onmessage = (message) => this.onMessage(generation, message.data)
      socket.onerror = () => socket.close()
      socket.onclose = (event) => this.onClose(generation, event?.code)
    } catch (error) {
      if (this.disposed || this.terminated || generation !== this.generation) return
      if (error instanceof ApiError) {
        if (error.status === 401 || error.code === 'invalid_session') {
          this.terminate(error)
          return
        }
        if (isTerminalScopeError(error)) {
          this.terminate(error)
          return
        }
      }
      this.scheduleReconnect()
    } finally {
      if (generation === this.generation) this.ticketAbort = null
    }
  }

  private onMessage(generation: number, raw: unknown): void {
    if (this.disposed || this.terminated || generation !== this.generation || typeof raw !== 'string') return
    let value: unknown
    try {
      value = JSON.parse(raw)
    } catch {
      return
    }
    if (!isRecord(value) || typeof value.revision !== 'number' || !Number.isFinite(value.revision)) return
    this.armHeartbeatTimer(generation)
    const revision = value.revision
    if (value.type === 'heartbeat') return
    const epoch = typeof value.epoch === 'string' && value.epoch ? value.epoch : null
    const epochChanged = epoch !== null && this.epoch !== null && epoch !== this.epoch
    if (epoch !== null) this.epoch = epoch
    if (
      !epochChanged &&
      (revision < this.snapshot.revision ||
        (revision === this.snapshot.revision && value.type !== 'hello'))
    ) {
      return
    }
    // A restarted process re-baselines from its (lower) counter: treat it as a
    // full reconciliation boundary rather than a stale/out-of-order message.
    // P0-FE-HELLO: gate revisionGap on this.established so an initial hello with
    // revision >= 2 establishes the baseline instead of triggering a duplicate
    // cold-start reconciliation wave.
    const previousRevision = epochChanged ? -1 : this.snapshot.revision
    const revisionGap = epochChanged || (this.established && revision > previousRevision + 1)
    const reconnectGap =
      value.type === 'hello' && this.established && (epochChanged || revision > previousRevision)
    const health = value.health
    const nextHealth: LiveHealth | null =
      health === 'live' || health === 'connecting' || health === 'reconnecting' ? health : null
    const updatedAt = typeof value.updated_at === 'string' ? Date.parse(value.updated_at) : Number.NaN
    this.reconnectAttempt = 0
    this.clearReconnectTimer()
    this.clearReconnectNotice()
    if (nextHealth === 'live') this.clearStaleTimer()
    else if (nextHealth) this.armStaleTimer()
    this.publish({
      revision,
      ...(Number.isFinite(updatedAt) ? { lastUpdatedAt: updatedAt } : {}),
      retrying: false,
      ...(nextHealth ? { health: nextHealth } : {}),
    })
    if (value.type === 'hello') this.established = true
    if (revisionGap || reconnectGap) {
      this.onUpdate({ resources: FULL_RECONCILE_RESOURCES, revision })
    } else if (
      value.type === 'update' &&
      Array.isArray(value.resources) &&
      value.resources.every((item) => typeof item === 'string')
    ) {
      this.onUpdate({
        resources: value.resources,
        revision,
        ...(typeof value.source === 'string' ? { source: value.source } : {}),
        ...(typeof value.captured_at === 'string' ? { capturedAt: value.captured_at } : {}),
      })
    }
  }

  private onClose(generation: number, code?: number): void {
    if (this.disposed || this.terminated || generation !== this.generation) return
    this.socket = null
    this.clearHeartbeatTimer()
    if (code === WS_CLOSE_REVOKED) {
      this.terminate(new ApiError(403, 'not_authorized', 'Доступ отозван или аккаунт отключён.'))
      return
    }
    if (code === WS_CLOSE_SUPERSEDED || code === WS_CLOSE_POLICY_VIOLATION) {
      // Controlled backoff when evicted by a newer session (4009) or policy
      // violation (1008) so parallel tabs never ping-pong reconnect storms.
      this.reconnectAttempt = Math.max(this.reconnectAttempt, 3)
    }
    // 4001 (auth failed / expired ticket) and normal closes re-acquire a fresh
    // ticket under bounded exponential backoff while staying quiet during grace.
    this.armReconnectNotice()
    this.armStaleTimer()
    this.scheduleReconnect()
  }

  private scheduleReconnect(): void {
    if (this.disposed || this.terminated || this.reconnectTimer) return
    this.armReconnectNotice()
    this.armStaleTimer()
    const delay = Math.min(1_000 * 2 ** this.reconnectAttempt, RECONNECT_MAX_MS)
    this.reconnectAttempt += 1
    this.reconnectTimer = setTimeout(() => {
      this.reconnectTimer = null
      void this.connect()
    }, delay)
  }

  /** Surface a failed reconnect only after it has actually been failing. */
  private armReconnectNotice(): void {
    if (this.reconnectNoticeTimer || this.disposed || this.terminated) return
    this.reconnectNoticeTimer = setTimeout(() => {
      this.reconnectNoticeTimer = null
      if (this.disposed || this.terminated || this.snapshot.health === 'live' || this.snapshot.health === 'stale') {
        return
      }
      this.publish({ health: this.automaticReconnectHealth(), retrying: true })
    }, CONNECTING_NOTICE_MS)
  }

  private clearReconnectNotice(): void {
    if (this.reconnectNoticeTimer) clearTimeout(this.reconnectNoticeTimer)
    this.reconnectNoticeTimer = null
  }

  private armStaleTimer(): void {
    if (this.staleTimer || this.disposed || this.terminated || this.snapshot.health === 'stale') return
    this.staleTimer = setTimeout(() => {
      this.staleTimer = null
      if (!this.disposed && !this.terminated && this.snapshot.health !== 'live') {
        this.publish({ health: 'stale', retrying: true })
      }
    }, STALE_AFTER_MS)
  }

  private clearReconnectTimer(): void {
    if (this.reconnectTimer) clearTimeout(this.reconnectTimer)
    this.reconnectTimer = null
  }

  private automaticReconnectHealth(): LiveHealth {
    if (this.snapshot.health === 'stale') return 'stale'
    return this.snapshot.lastUpdatedAt ? 'reconnecting' : 'connecting'
  }

  private clearStaleTimer(): void {
    if (this.staleTimer) clearTimeout(this.staleTimer)
    this.staleTimer = null
  }

  private armHeartbeatTimer(generation: number): void {
    this.clearHeartbeatTimer()
    if (
      this.disposed ||
      this.terminated ||
      (typeof document !== 'undefined' && document.visibilityState === 'hidden')
    ) return
    this.heartbeatTimer = setTimeout(() => {
      this.heartbeatTimer = null
      if (this.disposed || this.terminated || generation !== this.generation) return
      this.publish({ health: 'stale', retrying: true })
      this.socket?.close()
    }, HEARTBEAT_TIMEOUT_MS)
  }

  private clearHeartbeatTimer(): void {
    if (this.heartbeatTimer) clearTimeout(this.heartbeatTimer)
    this.heartbeatTimer = null
  }

  private readonly handleForeground = (): void => {
    if (
      this.disposed ||
      this.terminated ||
      typeof document === 'undefined' ||
      document.visibilityState !== 'visible'
    ) return
    if (this.socket) {
      this.armHeartbeatTimer(this.generation)
      return
    }
    if (!this.ticketAbort) this.retryNow()
  }

  private readonly handleVisibility = (): void => {
    if (typeof document !== 'undefined' && document.visibilityState === 'hidden') {
      this.clearHeartbeatTimer()
      return
    }
    this.handleForeground()
  }

  private attachLifecycle(): void {
    if (
      this.lifecycleAttached ||
      typeof window === 'undefined' ||
      typeof document === 'undefined'
    ) return
    this.lifecycleAttached = true
    window.addEventListener('focus', this.handleForeground)
    document.addEventListener('visibilitychange', this.handleVisibility)
  }

  private detachLifecycle(): void {
    if (
      !this.lifecycleAttached ||
      typeof window === 'undefined' ||
      typeof document === 'undefined'
    ) return
    this.lifecycleAttached = false
    window.removeEventListener('focus', this.handleForeground)
    document.removeEventListener('visibilitychange', this.handleVisibility)
  }

  private socketUrl(): string {
    const url = new URL('/miniapp/api/live', window.location.href)
    url.protocol = url.protocol === 'https:' ? 'wss:' : 'ws:'
    return url.toString()
  }

  private publish(patch: Partial<LiveSnapshot>): void {
    this.snapshot = { ...this.snapshot, ...patch }
    for (const listener of this.listeners) listener()
  }
}
