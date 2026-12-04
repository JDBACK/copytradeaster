// @vitest-environment jsdom
import '@testing-library/jest-dom/vitest'
import { afterEach, describe, expect, it, vi } from 'vitest'
import { cleanup, fireEvent, render, screen } from '@testing-library/react'
import { RiskRuler } from './components/RiskRuler'
import { installJsdomPolyfills } from '../test/fixtures'

installJsdomPolyfills()
afterEach(() => { cleanup(); vi.restoreAllMocks() })

const STEPS = ['0.005', '0.01', '0.015', '0.02', '0.03']
const wait = (ms: number) => new Promise((r) => setTimeout(r, ms))

function renderRuler(onPick: (fraction: string, opts?: { silent?: boolean }) => void) {
  render(<RiskRuler steps={STEPS} active="0.01" onPick={onPick} />)
  return screen.getByRole('radiogroup')
}

function stubMetrics(strip: HTMLElement): void {
  Object.defineProperties(strip, {
    clientWidth: { value: 320, configurable: true },
    scrollWidth: { value: 960, configurable: true },
  })
}

function stubGeometry(strip: HTMLElement): void {
  stubMetrics(strip)
  vi.spyOn(Element.prototype, 'getBoundingClientRect').mockImplementation(function (this: Element) {
    if (this === strip) return { left: 0, width: 320 } as DOMRect
    const fraction = (this as HTMLElement).dataset?.fraction
    if (fraction !== undefined) return { left: STEPS.indexOf(fraction) * 64 - strip.scrollLeft, width: 64 } as DOMRect
    return { left: 0, width: 0 } as DOMRect
  })
}

describe('RiskRuler wheel (gated, normalized, boundary-aware)', () => {
  it('ignores vertical wheel until activated and converts after activation', async () => {
    const onPick = vi.fn()
    const strip = renderRuler(onPick)
    stubMetrics(strip)
    expect(!fireEvent.wheel(strip, { deltaY: 100, deltaX: 0 })).toBe(false)
    expect(strip.scrollLeft).toBe(0)
    expect(onPick).not.toHaveBeenCalled()

    fireEvent.pointerDown(strip, { pointerType: 'touch', pointerId: 1 })
    expect(!fireEvent.wheel(strip, { deltaY: 100, deltaX: 0 })).toBe(true)
    await wait(50)
    expect(strip.scrollLeft).toBe(100)
  })

  it('normalizes line-mode deltas and skips zoom or horizontal trackpad deltas', async () => {
    const strip = renderRuler(vi.fn())
    stubMetrics(strip)
    fireEvent.pointerDown(strip, { pointerType: 'touch', pointerId: 1 })
    expect(fireEvent.wheel(strip, { deltaY: 100, ctrlKey: true })).toBe(true)
    expect(fireEvent.wheel(strip, { deltaY: 60, deltaX: 150 })).toBe(true)
    expect(strip.scrollLeft).toBe(0)

    fireEvent.wheel(strip, { deltaY: 2, deltaX: 0, deltaMode: 1 })
    await wait(50)
    expect(strip.scrollLeft).toBe(32)
  })

  it('releases outward scroll at edges and deactivates on outside press', async () => {
    const strip = renderRuler(vi.fn())
    stubMetrics(strip)
    fireEvent.pointerDown(strip, { pointerType: 'touch', pointerId: 1 })
    expect(fireEvent.wheel(strip, { deltaY: -80 })).toBe(true)
    expect(strip.scrollLeft).toBe(0)

    fireEvent.wheel(strip, { deltaY: 60 })
    await wait(50)
    expect(strip.scrollLeft).toBe(60)
    strip.scrollLeft = 640
    expect(fireEvent.wheel(strip, { deltaY: 80 })).toBe(true)
    expect(strip.scrollLeft).toBe(640)

    strip.scrollLeft = 0
    fireEvent.pointerDown(document.body)
    expect(fireEvent.wheel(strip, { deltaY: 100 })).toBe(true)
    expect(strip.scrollLeft).toBe(0)
  })
})

describe('RiskRuler mouse drag (capture semantics, scoped suppression)', () => {
  it('drags past threshold, swallows only the terminating click, and allows fresh clicks', async () => {
    const onPick = vi.fn()
    const strip = renderRuler(onPick)
    fireEvent.pointerDown(strip, { pointerType: 'mouse', button: 0, clientX: 200, pointerId: 1 })
    fireEvent.pointerMove(strip, { pointerType: 'mouse', clientX: 150, pointerId: 1 })
    expect(strip.classList.contains('dragging')).toBe(true)
    await wait(40)
    expect(strip.scrollLeft).toBe(50)
    fireEvent.pointerUp(strip, { pointerType: 'mouse', clientX: 150, pointerId: 1 })
    expect(strip.classList.contains('dragging')).toBe(false)
    expect(onPick).toHaveBeenCalledWith('0.005')

    onPick.mockClear()
    fireEvent.click(screen.getByRole('radio', { name: '3,0%' }))
    expect(onPick).not.toHaveBeenCalled()

    fireEvent.pointerDown(strip, { pointerType: 'mouse', button: 0, clientX: 300, pointerId: 2 })
    fireEvent.pointerUp(strip, { pointerType: 'mouse', clientX: 300, pointerId: 2 })
    fireEvent.click(screen.getByRole('radio', { name: '3,0%' }))
    expect(onPick).toHaveBeenCalledWith('0.03')
  })

  it('press without movement stays a plain click and pointercancel cleans up', async () => {
    const onPick = vi.fn()
    const strip = renderRuler(onPick)
    fireEvent.pointerDown(strip, { pointerType: 'mouse', button: 0, clientX: 200, pointerId: 1 })
    fireEvent.pointerUp(strip, { pointerType: 'mouse', clientX: 200, pointerId: 1 })
    fireEvent.click(screen.getByRole('radio', { name: '2,0%' }))
    expect(onPick).toHaveBeenCalledWith('0.02')

    fireEvent.pointerDown(strip, { pointerType: 'mouse', button: 0, clientX: 200, pointerId: 2 })
    fireEvent.pointerMove(strip, { pointerType: 'mouse', clientX: 150, pointerId: 2 })
    expect(strip.classList.contains('dragging')).toBe(true)
    fireEvent.pointerCancel(strip, { pointerType: 'mouse', pointerId: 2 })
    expect(strip.classList.contains('dragging')).toBe(false)
    await wait(40)
    onPick.mockClear()
    fireEvent.click(screen.getByRole('radio', { name: '1,5%' }))
    expect(onPick).toHaveBeenCalledWith('0.015')
  })
})

describe('RiskRuler programmatic settle travel and fallback', () => {
  it('tap fixes draft at once, travels to target, and ignores passing scroll frames', async () => {
    const onPick = vi.fn()
    const strip = renderRuler(onPick)
    stubGeometry(strip)
    fireEvent.click(screen.getByRole('radio', { name: '3,0%' }))
    expect(onPick).toHaveBeenCalledWith('0.03')
    expect(strip.classList.contains('animating')).toBe(true)
    onPick.mockClear()
    fireEvent.scroll(strip)
    await wait(400)
    expect(strip.scrollLeft).toBe(128)
    expect(strip.classList.contains('animating')).toBe(false)
    expect(onPick).not.toHaveBeenCalled()
  })

  it('a new gesture interrupts the animation from its physical position and keyboard picks tap', async () => {
    const onPick = vi.fn()
    const strip = renderRuler(onPick)
    stubGeometry(strip)
    fireEvent.click(screen.getByRole('radio', { name: '3,0%' }))
    await wait(50)
    const midLeft = strip.scrollLeft
    expect(midLeft).toBeGreaterThan(0)
    expect(midLeft).toBeLessThan(128)
    fireEvent.pointerDown(strip, { pointerType: 'touch', pointerId: 1 })
    expect(strip.classList.contains('animating')).toBe(false)
    await wait(400)
    expect(strip.scrollLeft).toBe(midLeft)

    fireEvent.keyDown(strip, { key: 'ArrowRight' })
    expect(onPick).toHaveBeenCalledWith('0.015')
    fireEvent.keyDown(strip, { key: 'Home' })
    expect(onPick).toHaveBeenCalledWith('0.005')
  })

  it('acknowledges centered step after settle fallback without re-announcing a tapped step', async () => {
    const onPick = vi.fn()
    const strip = renderRuler(onPick)
    fireEvent.pointerDown(strip, { pointerType: 'touch', pointerId: 1 })
    fireEvent.scroll(strip)
    await wait(40)
    expect(onPick).toHaveBeenCalledWith('0.005', { silent: true })
    await wait(250)
    expect(onPick).toHaveBeenCalledWith('0.005')

    onPick.mockClear()
    fireEvent.click(screen.getByRole('radio', { name: '0,5%' }))
    expect(onPick).toHaveBeenCalledWith('0.005')
    onPick.mockClear()
    fireEvent.scroll(strip)
    await wait(300)
    expect(onPick.mock.calls.filter((c) => c[1]?.silent !== true)).toHaveLength(0)
  }, 10000)
})
