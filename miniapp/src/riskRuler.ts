export const RULER_CELL_PX = 64
export const DRAG_THRESHOLD_PX = 6
export const SETTLE_QUIET_MS = 80
export const SETTLE_STABLE_FRAMES = 3
export const SELECTION_HAPTIC_MIN_MS = 50
export const WHEEL_LINE_PX = 16
export const WHEEL_PAGE_PX = 480

const EDGE_EPS_PX = 1

export function clampScroll(value: number, min: number, max: number): number {
  return Math.min(max, Math.max(min, value))
}

export function easeOutCubic(t: number): number {
  const u = 1 - Math.min(1, Math.max(0, t))
  return 1 - u * u * u
}

export function animationDurationMs(distancePx: number): number {
  const ratio = Math.min(1, Math.abs(distancePx) / (RULER_CELL_PX * 4))
  return Math.round(140 + 80 * ratio)
}

export function shouldSelectionHaptic(lastAt: number | null, now: number): boolean {
  return lastAt === null || now - lastAt >= SELECTION_HAPTIC_MIN_MS
}

export function normalizeWheelDelta(
  delta: number,
  deltaMode: number,
  linePx = WHEEL_LINE_PX,
  pagePx = WHEEL_PAGE_PX,
): number {
  return deltaMode === 1 ? delta * linePx : deltaMode === 2 ? delta * pagePx : delta
}

export type WheelDecision =
  | { action: 'native' }
  | { action: 'release' }
  | { action: 'convert'; px: number }

export function wheelIntent(input: {
  deltaX: number
  deltaY: number
  deltaMode: number
  ctrlKey: boolean
  metaKey: boolean
  activated: boolean
  scrollLeft: number
  maxScroll: number
  linePx?: number
  pagePx?: number
}): WheelDecision {
  if (input.ctrlKey || input.metaKey || !input.activated) return { action: 'native' }
  if (input.deltaY === 0 || Math.abs(input.deltaX) >= Math.abs(input.deltaY)) return { action: 'native' }
  const px = normalizeWheelDelta(
    input.deltaY,
    input.deltaMode,
    input.linePx ?? WHEEL_LINE_PX,
    input.pagePx ?? WHEEL_PAGE_PX,
  )
  if ((px < 0 && input.scrollLeft <= EDGE_EPS_PX) || (px > 0 && input.scrollLeft >= input.maxScroll - EDGE_EPS_PX)) {
    return { action: 'release' }
  }
  return { action: 'convert', px }
}
