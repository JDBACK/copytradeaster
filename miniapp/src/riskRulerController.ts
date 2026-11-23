/** Imperative DOM controller for the snap-strip RiskRuler (S2.5 + S3.4).
 *
 * Isolates scroll geometry, rAF settle animation, pointer-capture mouse drag,
 * gated vertical wheel conversion, keyboard picks and save-freeze cleanup from
 * the React component wrapper so RiskRuler.tsx stays declarative and short.
 * Live scroll frames compare directly against the controller's active fraction
 * instead of querying `[aria-checked="true"]` on every frame. */

import {
  DRAG_THRESHOLD_PX,
  SETTLE_QUIET_MS,
  SETTLE_STABLE_FRAMES,
  animationDurationMs,
  clampScroll,
  easeOutCubic,
  shouldSelectionHaptic,
  wheelIntent,
} from './riskRuler'
import { hapticImpact, hapticSelectionChanged } from './telegram'

interface AnimatorState {
  generation: number
  raf: number
  fraction: string
}

interface DragState {
  pointerId: number
  startX: number
  startLeft: number
  moved: boolean
  captured: boolean
}

export type RiskPickHandler = (fraction: string, opts?: { silent?: boolean }) => void

/** Exact edge padding so the first/last cell centers precisely under the
 *  fixed cursor regardless of bleed margins or WebKit scroll re-snapping. */
export function fitRulerPadding(strip: HTMLElement): void {
  const pad = Math.max(0, strip.clientWidth / 2 - 32)
  strip.style.paddingLeft = `${pad}px`
  strip.style.paddingRight = `${pad}px`
}

/** Paint the fish-eye: per-tick `--off` (0 at the strip center -> 1 at the
 *  edge) drives tick scale/label fade in CSS.  Reads and writes are batched to
 *  avoid layout thrashing on every scroll frame. */
export function paintRuler(strip: HTMLElement): string | null {
  const stripRect = strip.getBoundingClientRect()
  const mid = stripRect.left + stripRect.width / 2
  const half = Math.max(stripRect.width / 2, 1)
  const nodes = strip.querySelectorAll('[data-fraction]')
  const reads: { el: HTMLElement; center: number }[] = []
  for (const node of nodes) {
    const el = node as HTMLElement
    const rect = el.getBoundingClientRect()
    reads.push({ el, center: rect.left + rect.width / 2 })
  }
  let best: string | null = null
  let bestDist = Number.POSITIVE_INFINITY
  for (const { el, center } of reads) {
    const dist = Math.abs(center - mid)
    el.style.setProperty('--off', Math.min(1, dist / half).toFixed(3))
    if (dist < bestDist) {
      bestDist = dist
      best = el.dataset.fraction ?? null
    }
  }
  return best
}

function prefersReducedMotion(): boolean {
  return (
    typeof window.matchMedia === 'function' &&
    window.matchMedia('(prefers-reduced-motion: reduce)').matches
  )
}

function tickSelector(fraction: string): string {
  return `[data-fraction="${CSS.escape(fraction)}"]`
}

export class RiskRulerController {
  private strip: HTMLDivElement | null = null
  private steps: string[]
  private active: string
  private onPick: RiskPickHandler
  private disabled: boolean
  private wasDisabled: boolean
  private announced: string
  private lastSilent: string
  private lastStepHapticAt: number | null = null

  private scrollRaf: number | null = null
  private centerRaf: number | null = null
  private animator: AnimatorState | null = null
  private motionGen = 0
  private wheelAcc = 0
  private wheelRaf: number | null = null
  private settleTimer: number | null = null
  private settleRaf: number | null = null
  private settleLeft = 0
  private settleStable = 0
  private drag: DragState | null = null
  private dragRaf: number | null = null
  private pendingLeft = 0
  private blurHandler: (() => void) | null = null
  private suppressClick = false
  private activated = false

  private resizeObserver: ResizeObserver | null = null
  private onScrollEndListener: (() => void) | null = null
  private onWheelListener: ((event: WheelEvent) => void) | null = null
  private onDocumentPointerDown: ((event: Event) => void) | null = null

  constructor(opts: {
    steps: string[]
    active: string
    disabled: boolean
    onPick: RiskPickHandler
  }) {
    this.steps = opts.steps
    this.active = opts.active
    this.disabled = opts.disabled
    this.wasDisabled = opts.disabled
    this.onPick = opts.onPick
    this.announced = opts.active
    this.lastSilent = opts.active
  }

  update(opts: {
    steps: string[]
    active: string
    disabled: boolean
    onPick: RiskPickHandler
  }): void {
    this.steps = opts.steps
    if (opts.active !== this.active) {
      this.active = opts.active
      this.lastSilent = opts.active
    }
    this.onPick = opts.onPick
    const prevDisabled = this.wasDisabled
    this.disabled = opts.disabled
    if (this.strip) {
      if (opts.disabled) {
        this.interruptMotion()
        if (this.drag !== null) this.endDragCleanup()
        this.centerImmediately(this.active)
      } else if (prevDisabled) {
        this.centerImmediately(this.active)
        paintRuler(this.strip)
      }
    }
    this.wasDisabled = opts.disabled
  }

  attach(strip: HTMLDivElement): void {
    if (this.strip === strip) return
    this.detach()
    this.strip = strip

    fitRulerPadding(strip)
    if (this.active) this.centerImmediately(this.active)
    paintRuler(strip)

    if (typeof ResizeObserver !== 'undefined') {
      this.resizeObserver = new ResizeObserver(() => {
        if (this.strip !== strip) return
        fitRulerPadding(strip)
        if (this.active) this.centerImmediately(this.active)
        else paintRuler(strip)
      })
      this.resizeObserver.observe(strip)
    }

    if ('onscrollend' in strip) {
      this.onScrollEndListener = () => this.finalizeSettle()
      strip.addEventListener('scrollend', this.onScrollEndListener)
    }

    this.onWheelListener = (event: WheelEvent) => this.handleWheel(event)
    strip.addEventListener('wheel', this.onWheelListener, { passive: false })

    this.onDocumentPointerDown = (event: Event) => {
      if (this.strip && event.target instanceof Node && !this.strip.contains(event.target)) {
        this.activated = false
      }
    }
    document.addEventListener('pointerdown', this.onDocumentPointerDown, true)
  }

  detach(): void {
    this.interruptMotion()
    this.endDragCleanup()
    if (this.resizeObserver) {
      this.resizeObserver.disconnect()
      this.resizeObserver = null
    }
    if (this.strip && this.onScrollEndListener) {
      this.strip.removeEventListener('scrollend', this.onScrollEndListener)
      this.onScrollEndListener = null
    }
    if (this.strip && this.onWheelListener) {
      this.strip.removeEventListener('wheel', this.onWheelListener)
      this.onWheelListener = null
    }
    if (this.onDocumentPointerDown) {
      document.removeEventListener('pointerdown', this.onDocumentPointerDown, true)
      this.onDocumentPointerDown = null
    }
    this.strip = null
  }

  private cancelScrollWork(): void {
    if (this.scrollRaf !== null) {
      cancelAnimationFrame(this.scrollRaf)
      this.scrollRaf = null
    }
    if (this.settleTimer !== null) {
      window.clearTimeout(this.settleTimer)
      this.settleTimer = null
    }
    if (this.settleRaf !== null) {
      cancelAnimationFrame(this.settleRaf)
      this.settleRaf = null
    }
  }

  private stopAnimator(): void {
    this.motionGen += 1
    if (this.animator !== null) {
      cancelAnimationFrame(this.animator.raf)
      this.animator = null
    }
    this.strip?.classList.remove('animating')
  }

  private interruptMotion(): void {
    this.stopAnimator()
    this.cancelScrollWork()
    if (this.centerRaf !== null) {
      cancelAnimationFrame(this.centerRaf)
      this.centerRaf = null
    }
    if (this.wheelRaf !== null) {
      cancelAnimationFrame(this.wheelRaf)
      this.wheelRaf = null
    }
    this.wheelAcc = 0
  }

  private centerImmediately(fraction: string): void {
    const strip = this.strip
    if (!strip) return
    const jump = (): number | null => {
      const el = strip.querySelector(tickSelector(fraction)) as HTMLElement | null
      if (!el) return null
      const stripRect = strip.getBoundingClientRect()
      const elRect = el.getBoundingClientRect()
      const delta = elRect.left + elRect.width / 2 - (stripRect.left + stripRect.width / 2)
      strip.scrollTo({ left: strip.scrollLeft + delta, behavior: 'auto' })
      return delta
    }
    jump()
    if (this.centerRaf !== null) cancelAnimationFrame(this.centerRaf)
    this.centerRaf = requestAnimationFrame(() => {
      this.centerRaf = null
      if (this.strip !== strip) return
      const residual = jump()
      if (residual !== null && Math.abs(residual) > 1) paintRuler(strip)
    })
  }

  private animateToStep(fraction: string): void {
    const strip = this.strip
    if (!strip) return
    if (prefersReducedMotion()) {
      this.centerImmediately(fraction)
      return
    }
    const el = strip.querySelector(tickSelector(fraction)) as HTMLElement | null
    if (!el) return
    const stripRect = strip.getBoundingClientRect()
    const elRect = el.getBoundingClientRect()
    const maxScroll = Math.max(0, strip.scrollWidth - strip.clientWidth)
    const from = strip.scrollLeft
    const target = clampScroll(
      from + elRect.left + elRect.width / 2 - (stripRect.left + stripRect.width / 2),
      0,
      maxScroll,
    )
    if (Math.abs(target - from) <= 1) {
      paintRuler(strip)
      return
    }
    this.stopAnimator()
    const generation = this.motionGen
    const duration = animationDurationMs(Math.abs(target - from))
    const start = performance.now()
    strip.classList.add('animating')
    const state: AnimatorState = { generation, raf: 0, fraction }
    this.animator = state
    const step = () => {
      if (this.animator !== state || this.motionGen !== generation) return
      const t = Math.min(1, (performance.now() - start) / duration)
      strip.scrollLeft = from + (target - from) * easeOutCubic(t)
      if (t < 1) {
        state.raf = requestAnimationFrame(step)
        return
      }
      this.animator = null
      strip.classList.remove('animating')
      if (this.centerRaf !== null) cancelAnimationFrame(this.centerRaf)
      this.centerRaf = requestAnimationFrame(() => {
        this.centerRaf = null
        if (this.motionGen !== generation || this.strip !== strip) return
        this.centerImmediately(fraction)
      })
    }
    state.raf = requestAnimationFrame(step)
  }

  private finalizeSettle(): void {
    const strip = this.strip
    if (!strip || this.disabled) return
    if (this.animator !== null || this.drag !== null) return
    const best = paintRuler(strip)
    if (best === null || best === this.announced) return
    this.announced = best
    this.lastSilent = best
    this.onPick(best)
  }

  private scheduleSettleFallback(): void {
    if (this.settleTimer !== null) window.clearTimeout(this.settleTimer)
    this.settleTimer = window.setTimeout(() => {
      this.settleTimer = null
      const node = this.strip
      if (!node) return
      this.settleLeft = node.scrollLeft
      this.settleStable = 0
      const check = () => {
        this.settleRaf = null
        if (this.disabled || this.animator !== null || this.drag !== null) return
        const left = node.scrollLeft
        if (left === this.settleLeft) this.settleStable += 1
        else {
          this.settleLeft = left
          this.settleStable = 0
        }
        if (this.settleStable >= SETTLE_STABLE_FRAMES) this.finalizeSettle()
        else this.settleRaf = requestAnimationFrame(check)
      }
      this.settleRaf = requestAnimationFrame(check)
    }, SETTLE_QUIET_MS)
  }

  private settleAfterDrag(animate: boolean): void {
    const strip = this.strip
    if (!strip) return
    const best = paintRuler(strip)
    if (best === null) return
    if (best !== this.announced) {
      this.announced = best
      this.lastSilent = best
      this.onPick(best)
    }
    if (animate) this.animateToStep(best)
    else this.centerImmediately(best)
  }

  private endDragCleanup(): void {
    const strip = this.strip
    const state = this.drag
    if (state?.captured && strip && typeof strip.releasePointerCapture === 'function') {
      try {
        strip.releasePointerCapture(state.pointerId)
      } catch {
        /* capture already lost */
      }
    }
    this.drag = null
    if (this.dragRaf !== null) {
      cancelAnimationFrame(this.dragRaf)
      this.dragRaf = null
    }
    strip?.classList.remove('dragging')
    if (this.blurHandler !== null) {
      window.removeEventListener('blur', this.blurHandler)
      this.blurHandler = null
    }
  }

  private handleWheel(event: WheelEvent): void {
    const strip = this.strip
    if (!strip || this.disabled) return
    const maxScroll = Math.max(0, strip.scrollWidth - strip.clientWidth)
    const decision = wheelIntent({
      deltaX: event.deltaX,
      deltaY: event.deltaY,
      deltaMode: event.deltaMode,
      ctrlKey: event.ctrlKey,
      metaKey: event.metaKey,
      activated: this.activated,
      scrollLeft: strip.scrollLeft,
      maxScroll,
      pagePx: strip.clientWidth,
    })
    if (decision.action !== 'convert') return
    event.preventDefault()
    this.interruptMotion()
    this.wheelAcc += decision.px
    if (this.wheelRaf === null) {
      this.wheelRaf = requestAnimationFrame(() => {
        this.wheelRaf = null
        const node = this.strip
        const acc = this.wheelAcc
        this.wheelAcc = 0
        if (!node || this.disabled) return
        const limit = Math.max(0, node.scrollWidth - node.clientWidth)
        node.scrollLeft = clampScroll(node.scrollLeft + acc, 0, limit)
      })
    }
  }

  handleScroll = (): void => {
    if (this.disabled) return
    if (this.scrollRaf === null) {
      this.scrollRaf = requestAnimationFrame(() => {
        this.scrollRaf = null
        const strip = this.strip
        if (!strip || this.disabled) return
        const best = paintRuler(strip)
        if (this.animator !== null || best === null) return
        if (best !== this.active && best !== this.lastSilent) {
          this.lastSilent = best
          this.onPick(best, { silent: true })
          const now = performance.now()
          if (shouldSelectionHaptic(this.lastStepHapticAt, now)) {
            this.lastStepHapticAt = now
            hapticSelectionChanged()
          }
        }
      })
    }
    this.scheduleSettleFallback()
  }

  tap = (fraction: string): void => {
    if (this.disabled) return
    this.interruptMotion()
    this.suppressClick = false
    if (fraction !== this.active) hapticImpact('light')
    this.announced = fraction
    this.lastSilent = fraction
    this.onPick(fraction)
    this.animateToStep(fraction)
    const el = this.strip?.querySelector(tickSelector(fraction)) as HTMLElement | null
    el?.focus({ preventScroll: true })
  }

  onPointerDown = (event: { pointerType: string; button: number; pointerId: number; clientX: number }): void => {
    this.activated = true
    if (this.disabled) return
    this.interruptMotion()
    this.suppressClick = false
    if (event.pointerType !== 'mouse' || event.button !== 0) return
    const strip = this.strip
    if (!strip) return
    this.drag = {
      pointerId: event.pointerId,
      startX: event.clientX,
      startLeft: strip.scrollLeft,
      moved: false,
      captured: false,
    }
  }

  onPointerMove = (event: { pointerId: number; clientX: number }): void => {
    const state = this.drag
    const strip = this.strip
    if (!state || !strip || event.pointerId !== state.pointerId) return
    const dx = event.clientX - state.startX
    if (!state.moved) {
      if (Math.abs(dx) <= DRAG_THRESHOLD_PX) return
      state.moved = true
      if (typeof strip.setPointerCapture === 'function') {
        try {
          strip.setPointerCapture(event.pointerId)
          state.captured = true
        } catch {
          /* capture unsupported: drag still works inside the strip */
        }
      }
      strip.classList.add('dragging')
      const onWindowBlur = () => {
        if (this.drag === null) return
        this.endDragCleanup()
        this.settleAfterDrag(false)
      }
      this.blurHandler = onWindowBlur
      window.addEventListener('blur', onWindowBlur)
    }
    this.pendingLeft = state.startLeft - dx
    if (this.dragRaf === null) {
      this.dragRaf = requestAnimationFrame(() => {
        this.dragRaf = null
        const node = this.strip
        if (!node || this.drag === null) return
        node.scrollLeft = this.pendingLeft
      })
    }
  }

  onPointerUp = (event: { pointerId: number }): void => {
    const state = this.drag
    if (!state || event.pointerId !== state.pointerId) return
    const moved = state.moved
    this.endDragCleanup()
    if (!moved) return
    this.suppressClick = true
    this.settleAfterDrag(true)
  }

  onPointerCancel = (event: { pointerId: number }): void => {
    const state = this.drag
    if (!state || event.pointerId !== state.pointerId) return
    this.endDragCleanup()
    this.settleAfterDrag(false)
  }

  onLostPointerCapture = (event: { pointerId: number }): void => {
    const state = this.drag
    if (!state || event.pointerId !== state.pointerId) return
    this.endDragCleanup()
    this.settleAfterDrag(false)
  }

  onBlur = (relatedTarget: EventTarget | null): void => {
    if (!(relatedTarget instanceof Node) || !this.strip?.contains(relatedTarget)) {
      this.activated = false
    }
  }

  onClickCapture = (event: { stopPropagation: () => void; preventDefault: () => void }): void => {
    if (this.suppressClick) {
      this.suppressClick = false
      event.stopPropagation()
      event.preventDefault()
    }
  }

  onKeyDown = (event: { key: string; preventDefault: () => void }): void => {
    if (this.disabled || this.steps.length === 0) return
    const index = this.steps.indexOf(this.active)
    let next = -1
    if (event.key === 'ArrowRight' || event.key === 'ArrowDown') {
      next = Math.min(this.steps.length - 1, index + 1)
    } else if (event.key === 'ArrowLeft' || event.key === 'ArrowUp') {
      next = Math.max(0, index - 1)
    } else if (event.key === 'Home') {
      next = 0
    } else if (event.key === 'End') {
      next = this.steps.length - 1
    } else {
      return
    }
    event.preventDefault()
    this.tap(this.steps[next])
  }
}
