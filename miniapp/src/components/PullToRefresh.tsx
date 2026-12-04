import { useEffect, useRef, useState } from 'react'
import { PULL_IDLE, PULL_THRESHOLD_PX, createPullTracker, type PullState } from '../pullToRefresh'
import { hapticImpact, hapticNotify, setVerticalSwipes } from '../telegram'

const SETTLE_MS = 320
const REFRESH_REST_PX = 44
const isInsideHorizontalControl = (target: EventTarget | null) =>
  target instanceof Element && target.closest('.risk-ruler-wrap') !== null

export function PullToRefresh({ scroller, onRefresh }: {
  scroller: { current: HTMLElement | null }; onRefresh: () => Promise<unknown>
}) {
  const [state, setState] = useState<PullState>(PULL_IDLE)
  const refresh = useRef(onRefresh)
  useEffect(() => { refresh.current = onRefresh }, [onRefresh])

  useEffect(() => {
    const shell = scroller.current?.closest<HTMLElement>('.shell')
    if (!shell) return
    const dragging = state.phase === 'pulling' || state.phase === 'ready'
    const gap = state.phase === 'refreshing' ? Math.min(state.distance, REFRESH_REST_PX) : state.distance
    shell.style.setProperty('--pull-distance', `${gap}px`)
    shell.style.setProperty('--pull-progress', `${Math.min(1, state.distance / PULL_THRESHOLD_PX)}`)
    shell.style.setProperty('--pull-ease', dragging ? '0ms' : '260ms')
  }, [state, scroller])

  useEffect(() => {
    const element = scroller.current
    if (!element) return
    const tracker = createPullTracker()
    const ac = new AbortController()
    let mouseAc: AbortController | null = null
    let busy = false
    let disposed = false
    let lastPhase = 'idle'
    let swipesHeld = false
    let settle: ReturnType<typeof setTimeout> | null = null

    const clearSettle = () => { if (settle !== null) { clearTimeout(settle); settle = null } }
    const releaseSwipes = () => { if (swipesHeld) { swipesHeld = false; setVerticalSwipes(true) } }
    const begin = (x: number, y: number) => {
      if (busy || disposed) return
      clearSettle()
      lastPhase = 'idle'
      const atTop = element.scrollTop <= 0
      tracker.start(x, y, atTop)
      if (atTop) { swipesHeld = true; setVerticalSwipes(false) }
    }
    const move = (x: number, y: number, claim: (() => void) | null) => {
      if (disposed) return
      const gesture = tracker.move(x, y)
      if (!gesture.owned) return
      claim?.()
      if (gesture.phase === 'ready' && lastPhase !== 'ready') hapticImpact('light')
      lastPhase = gesture.phase
      setState({ phase: gesture.phase, distance: gesture.distance })
    }
    const finish = (cancelled: boolean) => {
      releaseSwipes()
      if (busy || disposed) return
      const { state: next, refresh: trigger } = tracker.release()
      if (cancelled || !trigger) { setState(cancelled ? tracker.cancel() : next); return }
      busy = true
      setState(next)
      hapticImpact('medium')
      void Promise.resolve(refresh.current())
        .then(() => { if (!disposed) hapticNotify('success') }, () => { if (!disposed) hapticNotify('error') })
        .finally(() => {
          busy = false
          if (disposed) return
          clearSettle()
          settle = setTimeout(() => { settle = null; if (!disposed) setState(PULL_IDLE) }, SETTLE_MS)
        })
    }

    const { signal } = ac
    element.addEventListener('touchstart', (e: TouchEvent) => {
      if (e.touches.length === 1 && !isInsideHorizontalControl(e.target) && e.touches[0]) begin(e.touches[0].clientX, e.touches[0].clientY)
    }, { passive: true, signal })
    element.addEventListener('touchmove', (e: TouchEvent) => {
      if (e.touches[0]) move(e.touches[0].clientX, e.touches[0].clientY, () => { if (e.cancelable) e.preventDefault() })
    }, { passive: false, signal })
    element.addEventListener('touchend', () => finish(false), { signal })
    element.addEventListener('touchcancel', () => finish(true), { signal })
    element.addEventListener('mousedown', (e: MouseEvent) => {
      if (e.button !== 0 || isInsideHorizontalControl(e.target)) return
      begin(e.clientX, e.clientY)
      mouseAc?.abort()
      mouseAc = new AbortController()
      const ms = mouseAc.signal
      window.addEventListener('mousemove', (ev) => move(ev.clientX, ev.clientY, () => ev.preventDefault()), { signal: ms })
      window.addEventListener('mouseup', () => { mouseAc?.abort(); mouseAc = null; finish(false) }, { signal: ms })
    }, { signal })

    return () => { disposed = true; ac.abort(); mouseAc?.abort(); clearSettle(); releaseSwipes() }
  }, [scroller])

  return (
    <div className="pull-refresh" data-phase={state.phase}>
      <span className="pull-refresh-spinner" aria-hidden>
        <svg width="19" height="19" viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth="2.4" strokeLinecap="round">
          <path d="M12 3.4a8.6 8.6 0 1 0 8.6 8.6" />
        </svg>
      </span>
      <span className="visually-hidden" role="status" aria-live="polite">
        {state.phase === 'ready' ? 'Отпустите для обновления' : state.phase === 'refreshing' ? 'Обновляем…' : ''}
      </span>
    </div>
  )
}
