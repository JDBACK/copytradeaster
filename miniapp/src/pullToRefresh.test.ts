import { describe, expect, it } from 'vitest'
import {
  createPullTracker, PULL_MAX_PX, PULL_SLOP_PX, PULL_THRESHOLD_PX, pullDistance, pullPhase,
} from './pullToRefresh'

describe('pull-to-refresh model', () => {
  it('follows 1:1 below threshold, damps overshoot, and reports ready at threshold', () => {
    expect([pullDistance(0), pullDistance(-40), pullDistance(Number.NaN), pullDistance(20), pullDistance(PULL_THRESHOLD_PX)])
      .toEqual([0, 0, 0, 20, PULL_THRESHOLD_PX])
    const damped = pullDistance(PULL_THRESHOLD_PX + 100)
    expect(damped).toBeGreaterThan(PULL_THRESHOLD_PX)
    expect(damped).toBeLessThan(PULL_THRESHOLD_PX + 100)
    expect(pullDistance(10_000)).toBe(PULL_MAX_PX)
    expect(pullPhase(PULL_THRESHOLD_PX - 1)).toBe('pulling')
    expect(pullPhase(PULL_THRESHOLD_PX)).toBe('ready')
  })

  it('disarms away from top, on upward reversal, and on diagonal drags', () => {
    const away = createPullTracker()
    away.start(0, 100, false)
    expect(away.move(0, 260)).toEqual({ distance: 0, phase: 'idle', owned: false })
    expect(away.release()).toEqual({ state: { phase: 'idle', distance: 0 }, refresh: false })

    const reverse = createPullTracker()
    reverse.start(10, 200, true)
    expect(reverse.move(10, 200 + PULL_SLOP_PX).owned).toBe(false)
    expect(reverse.move(10, 120).owned).toBe(false)
    expect(reverse.move(10, 320).owned).toBe(false)

    const diag = createPullTracker()
    diag.start(0, 200, true)
    expect(diag.move(40, 230).owned).toBe(false)
  })

  it('owns vertical pulls, refreshes only past threshold, and never refreshes on cancel', () => {
    const short = createPullTracker()
    short.start(0, 200, true)
    short.move(2, 230)
    expect(short.release()).toEqual({ state: { phase: 'idle', distance: 0 }, refresh: false })

    const long = createPullTracker()
    long.start(0, 200, true)
    expect(long.move(2, 200 + PULL_THRESHOLD_PX + 10).phase).toBe('ready')
    expect(long.release()).toMatchObject({ refresh: true, state: { phase: 'refreshing' } })

    const cancelled = createPullTracker()
    cancelled.start(0, 0, true)
    cancelled.move(0, PULL_THRESHOLD_PX + 20)
    expect(cancelled.cancel()).toEqual({ phase: 'idle', distance: 0 })
    expect(cancelled.release().refresh).toBe(false)
  })
})
