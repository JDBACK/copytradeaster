import {
  DRAG_THRESHOLD_PX, SETTLE_QUIET_MS, SETTLE_STABLE_FRAMES,
  animationDurationMs, clampScroll, easeOutCubic, shouldSelectionHaptic, wheelIntent,
} from './riskRuler'
import { hapticImpact, hapticSelectionChanged } from './telegram'

interface DragState { pointerId: number; startX: number; startLeft: number; moved: boolean; captured: boolean }
type RafSlot = 'scroll' | 'center' | 'wheel' | 'settle' | 'drag' | 'anim'
type ControllerOpts = { steps: string[]; active: string; disabled: boolean; onPick: RiskPickHandler }

export type RiskPickHandler = (fraction: string, opts?: { silent?: boolean }) => void

export function fitRulerPadding(strip: HTMLElement): void {
  const pad = Math.max(0, strip.clientWidth / 2 - 32)
  strip.style.paddingLeft = `${pad}px`
  strip.style.paddingRight = `${pad}px`
}

export function paintRuler(strip: HTMLElement): string | null {
  const sr = strip.getBoundingClientRect()
  const mid = sr.left + sr.width / 2
  const half = Math.max(sr.width / 2, 1)
  // Batch layout reads before style writes to avoid per-tick layout thrashing.
  const reads = Array.from(strip.querySelectorAll<HTMLElement>('[data-fraction]'), (el) => {
    const r = el.getBoundingClientRect()
    return { el, center: r.left + r.width / 2 }
  })
  let best: string | null = null
  let bestDist = Number.POSITIVE_INFINITY
  for (const { el, center } of reads) {
    const dist = Math.abs(center - mid)
    el.style.setProperty('--off', Math.min(1, dist / half).toFixed(3))
    if (dist < bestDist) { bestDist = dist; best = el.dataset.fraction ?? null }
  }
  return best
}

const prefersReducedMotion = () =>
  typeof window.matchMedia === 'function' && window.matchMedia('(prefers-reduced-motion: reduce)').matches
const tickSelector = (fraction: string) => `[data-fraction="${CSS.escape(fraction)}"]`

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
  private rafs: Partial<Record<RafSlot, number>> = {}
  private animating = false
  private motionGen = 0
  private wheelAcc = 0
  private settleTimer: number | null = null
  private drag: DragState | null = null
  private pendingLeft = 0
  private suppressClick = false
  private activated = false
  private resizeObserver: ResizeObserver | null = null
  private domAc: AbortController | null = null
  private blurAc: AbortController | null = null

  constructor(opts: ControllerOpts) {
    this.steps = opts.steps
    this.active = this.announced = this.lastSilent = opts.active
    this.disabled = this.wasDisabled = opts.disabled
    this.onPick = opts.onPick
  }

  update(opts: ControllerOpts): void {
    this.steps = opts.steps
    if (opts.active !== this.active) this.active = this.lastSilent = opts.active
    this.onPick = opts.onPick
    const prevDisabled = this.wasDisabled
    this.disabled = this.wasDisabled = opts.disabled
    if (!this.strip) return
    if (opts.disabled) {
      this.interruptMotion()
      if (this.drag) this.endDragCleanup()
      this.centerImmediately(this.active)
    } else if (prevDisabled) {
      this.centerImmediately(this.active)
      paintRuler(this.strip)
    }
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

    const ac = new AbortController()
    this.domAc = ac
    if ('onscrollend' in strip) strip.addEventListener('scrollend', () => this.finalizeSettle(), { signal: ac.signal })
    strip.addEventListener('wheel', (e: WheelEvent) => this.handleWheel(e), { passive: false, signal: ac.signal })
    document.addEventListener(
      'pointerdown',
      (e: Event) => { if (this.strip && e.target instanceof Node && !this.strip.contains(e.target)) this.activated = false },
      { capture: true, signal: ac.signal },
    )
  }

  detach(): void {
    this.interruptMotion()
    this.endDragCleanup()
    this.resizeObserver?.disconnect()
    this.domAc?.abort()
    this.resizeObserver = this.domAc = this.strip = null
  }

  private clearRaf(slot: RafSlot): void {
    if (this.rafs[slot] !== undefined) { cancelAnimationFrame(this.rafs[slot]!); delete this.rafs[slot] }
  }

  private maxScroll = (strip: HTMLElement) => Math.max(0, strip.scrollWidth - strip.clientWidth)

  private centerDelta(strip: HTMLElement, fraction: string): number | null {
    const el = strip.querySelector<HTMLElement>(tickSelector(fraction))
    if (!el) return null
    const sr = strip.getBoundingClientRect()
    const er = el.getBoundingClientRect()
    return er.left + er.width / 2 - (sr.left + sr.width / 2)
  }

  private commitPick(best: string): void {
    if (best === this.announced) return
    this.announced = this.lastSilent = best
    this.onPick(best)
  }

  private stopAnimator(): void {
    this.motionGen += 1
    this.clearRaf('anim')
    this.animating = false
    this.strip?.classList.remove('animating')
  }

  private interruptMotion(): void {
    this.stopAnimator()
    for (const slot of ['scroll', 'settle', 'center', 'wheel'] as const) this.clearRaf(slot)
    if (this.settleTimer !== null) { window.clearTimeout(this.settleTimer); this.settleTimer = null }
    this.wheelAcc = 0
  }

  private centerImmediately(fraction: string): void {
    const strip = this.strip
    if (!strip) return
    const jump = (): number | null => {
      const delta = this.centerDelta(strip, fraction)
      if (delta === null) return null
      strip.scrollTo({ left: strip.scrollLeft + delta, behavior: 'auto' })
      return delta
    }
    jump()
    this.clearRaf('center')
    this.rafs.center = requestAnimationFrame(() => {
      delete this.rafs.center
      if (this.strip !== strip) return
      const residual = jump()
      if (residual !== null && Math.abs(residual) > 1) paintRuler(strip)
    })
  }

  private animateToStep(fraction: string): void {
    const strip = this.strip
    if (!strip) return
    if (prefersReducedMotion()) { this.centerImmediately(fraction); return }
    const delta = this.centerDelta(strip, fraction)
    if (delta === null) return
    const from = strip.scrollLeft
    const target = clampScroll(from + delta, 0, this.maxScroll(strip))
    if (Math.abs(target - from) <= 1) { paintRuler(strip); return }
    this.stopAnimator()
    const gen = this.motionGen
    const duration = animationDurationMs(Math.abs(target - from))
    const start = performance.now()
    this.animating = true
    strip.classList.add('animating')
    const step = () => {
      if (!this.animating || this.motionGen !== gen) return
      const t = Math.min(1, (performance.now() - start) / duration)
      strip.scrollLeft = from + (target - from) * easeOutCubic(t)
      if (t < 1) { this.rafs.anim = requestAnimationFrame(step); return }
      delete this.rafs.anim
      this.animating = false
      strip.classList.remove('animating')
      this.clearRaf('center')
      this.rafs.center = requestAnimationFrame(() => {
        delete this.rafs.center
        if (this.motionGen === gen && this.strip === strip) this.centerImmediately(fraction)
      })
    }
    this.rafs.anim = requestAnimationFrame(step)
  }

  private finalizeSettle(): void {
    const strip = this.strip
    if (!strip || this.disabled || this.animating || this.drag) return
    const best = paintRuler(strip)
    if (best !== null) this.commitPick(best)
  }

  private scheduleSettleFallback(): void {
    if (this.settleTimer !== null) window.clearTimeout(this.settleTimer)
    this.settleTimer = window.setTimeout(() => {
      this.settleTimer = null
      const node = this.strip
      if (!node) return
      let lastLeft = node.scrollLeft
      let stable = 0
      const check = () => {
        delete this.rafs.settle
        if (this.disabled || this.animating || this.drag) return
        if (node.scrollLeft === lastLeft) stable += 1
        else { lastLeft = node.scrollLeft; stable = 0 }
        if (stable >= SETTLE_STABLE_FRAMES) this.finalizeSettle()
        else this.rafs.settle = requestAnimationFrame(check)
      }
      this.rafs.settle = requestAnimationFrame(check)
    }, SETTLE_QUIET_MS)
  }

  private settleAfterDrag(animate: boolean): void {
    const best = this.strip ? paintRuler(this.strip) : null
    if (best === null) return
    this.commitPick(best)
    if (animate) this.animateToStep(best)
    else this.centerImmediately(best)
  }

  private endDragCleanup(): void {
    if (this.drag?.captured && this.strip && typeof this.strip.releasePointerCapture === 'function') {
      try { this.strip.releasePointerCapture(this.drag.pointerId) } catch {}
    }
    this.drag = null
    this.clearRaf('drag')
    this.strip?.classList.remove('dragging')
    this.blurAc?.abort()
    this.blurAc = null
  }

  private handleWheel(event: WheelEvent): void {
    const strip = this.strip
    if (!strip || this.disabled) return
    const decision = wheelIntent({
      deltaX: event.deltaX, deltaY: event.deltaY, deltaMode: event.deltaMode,
      ctrlKey: event.ctrlKey, metaKey: event.metaKey, activated: this.activated,
      scrollLeft: strip.scrollLeft, maxScroll: this.maxScroll(strip), pagePx: strip.clientWidth,
    })
    if (decision.action !== 'convert') return
    event.preventDefault()
    this.interruptMotion()
    this.wheelAcc += decision.px
    if (this.rafs.wheel === undefined) {
      this.rafs.wheel = requestAnimationFrame(() => {
        delete this.rafs.wheel
        const acc = this.wheelAcc
        this.wheelAcc = 0
        if (this.strip && !this.disabled) {
          this.strip.scrollLeft = clampScroll(this.strip.scrollLeft + acc, 0, this.maxScroll(this.strip))
        }
      })
    }
  }

  handleScroll = (): void => {
    if (this.disabled) return
    if (this.rafs.scroll === undefined) {
      this.rafs.scroll = requestAnimationFrame(() => {
        delete this.rafs.scroll
        if (!this.strip || this.disabled) return
        const best = paintRuler(this.strip)
        if (this.animating || best === null || best === this.active || best === this.lastSilent) return
        this.lastSilent = best
        this.onPick(best, { silent: true })
        const now = performance.now()
        if (shouldSelectionHaptic(this.lastStepHapticAt, now)) {
          this.lastStepHapticAt = now
          hapticSelectionChanged()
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
    this.announced = this.lastSilent = fraction
    this.onPick(fraction)
    this.animateToStep(fraction)
    this.strip?.querySelector<HTMLElement>(tickSelector(fraction))?.focus({ preventScroll: true })
  }

  onPointerDown = (e: { pointerType: string; button: number; pointerId: number; clientX: number }): void => {
    this.activated = true
    if (this.disabled) return
    this.interruptMotion()
    this.suppressClick = false
    if (e.pointerType !== 'mouse' || e.button !== 0 || !this.strip) return
    this.drag = { pointerId: e.pointerId, startX: e.clientX, startLeft: this.strip.scrollLeft, moved: false, captured: false }
  }

  onPointerMove = (e: { pointerId: number; clientX: number }): void => {
    const state = this.drag
    const strip = this.strip
    if (!state || !strip || e.pointerId !== state.pointerId) return
    const dx = e.clientX - state.startX
    if (!state.moved) {
      if (Math.abs(dx) <= DRAG_THRESHOLD_PX) return
      state.moved = true
      if (typeof strip.setPointerCapture === 'function') {
        try { strip.setPointerCapture(e.pointerId); state.captured = true } catch {}
      }
      strip.classList.add('dragging')
      const blurAc = new AbortController()
      this.blurAc = blurAc
      window.addEventListener('blur', () => {
        if (!this.drag) return
        this.endDragCleanup()
        this.settleAfterDrag(false)
      }, { signal: blurAc.signal })
    }
    this.pendingLeft = state.startLeft - dx
    if (this.rafs.drag === undefined) {
      this.rafs.drag = requestAnimationFrame(() => {
        delete this.rafs.drag
        if (this.strip && this.drag) this.strip.scrollLeft = this.pendingLeft
      })
    }
  }

  onPointerUp = (e: { pointerId: number }): void => {
    const state = this.drag
    if (!state || e.pointerId !== state.pointerId) return
    const { moved } = state
    this.endDragCleanup()
    if (!moved) return
    this.suppressClick = true
    this.settleAfterDrag(true)
  }

  private cancelDrag = (e: { pointerId: number }): void => {
    if (!this.drag || e.pointerId !== this.drag.pointerId) return
    this.endDragCleanup()
    this.settleAfterDrag(false)
  }

  onPointerCancel = this.cancelDrag
  onLostPointerCapture = this.cancelDrag

  onBlur = (relatedTarget: EventTarget | null): void => {
    if (!(relatedTarget instanceof Node) || !this.strip?.contains(relatedTarget)) this.activated = false
  }

  onClickCapture = (e: { stopPropagation: () => void; preventDefault: () => void }): void => {
    if (!this.suppressClick) return
    this.suppressClick = false
    e.stopPropagation()
    e.preventDefault()
  }

  onKeyDown = (e: { key: string; preventDefault: () => void }): void => {
    if (this.disabled || !this.steps.length) return
    const idx = this.steps.indexOf(this.active)
    const last = this.steps.length - 1
    const target: Record<string, number> = {
      ArrowRight: Math.min(last, idx + 1), ArrowDown: Math.min(last, idx + 1),
      ArrowLeft: Math.max(0, idx - 1), ArrowUp: Math.max(0, idx - 1),
      Home: 0, End: last,
    }
    const next = target[e.key]
    if (next === undefined) return
    e.preventDefault()
    this.tap(this.steps[next])
  }
}
