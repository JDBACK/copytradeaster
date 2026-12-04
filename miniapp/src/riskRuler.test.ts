import { describe, expect, it } from 'vitest'
import {
  animationDurationMs, clampScroll, easeOutCubic, normalizeWheelDelta,
  RULER_CELL_PX, SELECTION_HAPTIC_MIN_MS, shouldSelectionHaptic, wheelIntent,
} from './riskRuler'

describe('riskRuler pure helpers', () => {
  it('clamps scroll, eases monotonically, scales duration, and rate-limits haptics', () => {
    expect([clampScroll(50, 0, 100), clampScroll(-5, 0, 100), clampScroll(150, 0, 100)]).toEqual([50, 0, 100])
    expect([easeOutCubic(0), easeOutCubic(1), easeOutCubic(-0.5), easeOutCubic(1.5)]).toEqual([0, 1, 0, 1])
    let prev = 0
    for (let i = 1; i <= 20; i++) {
      const value = easeOutCubic(i / 20)
      expect(value).toBeGreaterThan(prev)
      prev = value
    }
    expect([
      animationDurationMs(0), animationDurationMs(RULER_CELL_PX),
      animationDurationMs(RULER_CELL_PX * 4), animationDurationMs(RULER_CELL_PX * 12),
    ]).toEqual([140, 160, 220, 220])
    expect(animationDurationMs(RULER_CELL_PX * 2)).toBeGreaterThan(animationDurationMs(RULER_CELL_PX))
    expect(shouldSelectionHaptic(null, 1000)).toBe(true)
    expect(shouldSelectionHaptic(1000, 1000 + SELECTION_HAPTIC_MIN_MS - 1)).toBe(false)
    expect(shouldSelectionHaptic(1000, 1000 + SELECTION_HAPTIC_MIN_MS)).toBe(true)
  })

  it.each([
    [42, 0, undefined, undefined, 42],
    [-7.5, 0, undefined, undefined, -7.5],
    [3, 1, undefined, undefined, 48],
    [1, 2, undefined, undefined, 480],
    [1, 2, 16, 300, 300],
  ] as const)('normalizeWheelDelta(%s, %s) -> %s', (d, mode, line, page, expected) => {
    expect(normalizeWheelDelta(d, mode, line, page)).toBe(expected)
  })

  const base = {
    deltaX: 0, deltaY: 100, deltaMode: 0, ctrlKey: false, metaKey: false,
    activated: true, scrollLeft: 50, maxScroll: 500,
  }

  it.each([
    ['activated vertical', {}, { action: 'convert', px: 100 }],
    ['plain hover', { activated: false }, { action: 'native' }],
    ['horizontal trackpad', { deltaX: 150 }, { action: 'native' }],
    ['equal diagonal', { deltaX: -100 }, { action: 'native' }],
    ['zero delta', { deltaY: 0, deltaX: 0 }, { action: 'native' }],
    ['ctrl zoom', { ctrlKey: true }, { action: 'native' }],
    ['meta zoom', { metaKey: true }, { action: 'native' }],
    ['line mode', { deltaY: 2, deltaMode: 1 }, { action: 'convert', px: 32 }],
    ['outward low edge', { deltaY: -80, scrollLeft: 0 }, { action: 'release' }],
    ['outward high edge', { deltaY: 80, scrollLeft: 500 }, { action: 'release' }],
    ['inward from low edge', { deltaY: 80, scrollLeft: 0 }, { action: 'convert', px: 80 }],
    ['inward from high edge', { deltaY: -80, scrollLeft: 500 }, { action: 'convert', px: -80 }],
  ])('wheelIntent: %s', (_label, overrides, expected) => {
    expect(wheelIntent({ ...base, ...overrides })).toEqual(expected)
  })
})
