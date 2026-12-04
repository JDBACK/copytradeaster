export const PULL_THRESHOLD_PX = 64
export const PULL_SLOP_PX = 6
export const PULL_MAX_PX = 96

export type PullPhase = 'idle' | 'pulling' | 'ready' | 'refreshing'

export interface PullState {
  phase: PullPhase
  distance: number
}

export const PULL_IDLE: PullState = { phase: 'idle', distance: 0 }

export function pullDistance(delta: number): number {
  if (!Number.isFinite(delta) || delta <= 0) return 0
  if (delta <= PULL_THRESHOLD_PX) return delta
  return Math.min(PULL_MAX_PX, PULL_THRESHOLD_PX + (delta - PULL_THRESHOLD_PX) * 0.34)
}

export function pullPhase(distance: number): PullPhase {
  return distance >= PULL_THRESHOLD_PX ? 'ready' : 'pulling'
}

export interface PullGesture {
  distance: number
  phase: PullPhase
  owned: boolean
}

export interface PullTracker {
  start(x: number, y: number, atTop: boolean): void
  move(x: number, y: number): PullGesture
  release(): { state: PullState; refresh: boolean }
  cancel(): PullState
  current(): PullGesture
}

export function createPullTracker(): PullTracker {
  let startX = 0
  let startY = 0
  let armed = false
  let owned = false
  let distance = 0
  const current = (): PullGesture => ({
    distance,
    phase: owned && distance > 0 ? pullPhase(distance) : 'idle',
    owned,
  })
  const reset = (): PullState => {
    armed = false
    owned = false
    distance = 0
    return PULL_IDLE
  }
  return {
    start(x, y, atTop) {
      startX = x
      startY = y
      armed = atTop
      owned = false
      distance = 0
    },
    move(x, y) {
      if (!armed) return current()
      const delta = y - startY
      if (!owned) {
        if (delta < -PULL_SLOP_PX) {
          armed = false
          return current()
        }
        if (delta <= PULL_SLOP_PX || Math.abs(x - startX) >= delta) return current()
        owned = true
      }
      distance = pullDistance(delta)
      return current()
    },
    release() {
      const refresh = owned && distance >= PULL_THRESHOLD_PX
      const state = refresh ? { phase: 'refreshing' as const, distance } : PULL_IDLE
      reset()
      return { state, refresh }
    },
    cancel: reset,
    current,
  }
}
