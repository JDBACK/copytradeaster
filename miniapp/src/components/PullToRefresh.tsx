/** Pull-down at the top of the scroll surface = one explicit refresh.
 *
 * This replaces every manual "Обновить" affordance: nothing in the app asks a
 * user to re-read data, and when they do want to force a read they pull, the
 * way they already do in any exchange app. The gesture stays inside our own
 * scroller and only arms when the content is already at its top, so ordinary
 * scrolling and Telegram's sheet drag keep working everywhere else.
 */

import { useEffect, useRef, useState } from 'react'
import { PULL_IDLE, PULL_THRESHOLD_PX, createPullTracker, type PullState } from '../pullToRefresh'
import { hapticImpact, hapticNotify, setVerticalSwipes } from '../telegram'

/** How long the finished indicator stays before folding away. */
const SETTLE_MS = 320
/** Height the gap rests at while the refresh is in flight: enough for the
 *  spinner, not the whole distance the finger travelled. A phone-sized screen
 *  should not stay pushed down by a 90 px pull for a second. */
const REFRESH_REST_PX = 44

function isInsideHorizontalControl(target: EventTarget | null): boolean {
  return target instanceof Element && target.closest('.risk-ruler-wrap') !== null
}

export function PullToRefresh({
  scroller,
  onRefresh,
}: {
  scroller: { current: HTMLElement | null }
  onRefresh: () => Promise<unknown>
}) {
  const [state, setState] = useState<PullState>(PULL_IDLE)
  const refresh = useRef(onRefresh)

  // Refs must not be written during render; the latest callback is picked up
  // after commit and read only from gesture handlers.
  useEffect(() => {
    refresh.current = onRefresh
  }, [onRefresh])

  useEffect(() => {
    const shell = scroller.current?.closest<HTMLElement>('.shell')
    if (!shell) return
    const dragging = state.phase === 'pulling' || state.phase === 'ready'
    const gap =
      state.phase === 'refreshing' ? Math.min(state.distance, REFRESH_REST_PX) : state.distance
    shell.style.setProperty('--pull-distance', `${gap}px`)
    shell.style.setProperty('--pull-progress', `${Math.min(1, state.distance / PULL_THRESHOLD_PX)}`)
    shell.style.setProperty('--pull-ease', dragging ? '0ms' : '260ms')
  }, [state, scroller])

  useEffect(() => {
    const element = scroller.current
    if (!element) return
    const tracker = createPullTracker()
    let busy = false
    let disposed = false
    let lastPhase = 'idle'
    // Telegram owns the vertical drag unless this gesture actually took it.
    let swipesHeld = false
    let settle: ReturnType<typeof setTimeout> | null = null

    const clearSettle = () => {
      if (settle !== null) {
        clearTimeout(settle)
        settle = null
      }
    }

    const begin = (x: number, y: number) => {
      if (busy || disposed) return
      // Cancel any pending fold-away timer so a new pull started within 320 ms
      // is never wiped back to PULL_IDLE mid-drag.
      clearSettle()
      lastPhase = 'idle'
      const atTop = element.scrollTop <= 0
      tracker.start(x, y, atTop)
      if (atTop) {
        swipesHeld = true
        setVerticalSwipes(false)
      }
    }

    const releaseSwipes = () => {
      if (!swipesHeld) return
      swipesHeld = false
      setVerticalSwipes(true)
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
      if (cancelled || !trigger) {
        setState(cancelled ? tracker.cancel() : next)
        return
      }
      busy = true
      setState(next)
      hapticImpact('medium')
      void Promise.resolve(refresh.current())
        .then(
          () => {
            if (!disposed) hapticNotify('success')
          },
          () => {
            if (!disposed) hapticNotify('error')
          },
        )
        .finally(() => {
          busy = false
          if (disposed) return
          clearSettle()
          settle = setTimeout(() => {
            settle = null
            if (!disposed) setState(PULL_IDLE)
          }, SETTLE_MS)
        })
    }

    const touchStart = (event: TouchEvent) => {
      if (event.touches.length !== 1 || isInsideHorizontalControl(event.target)) return
      const touch = event.touches[0]
      if (touch) begin(touch.clientX, touch.clientY)
    }
    const touchMove = (event: TouchEvent) => {
      const touch = event.touches[0]
      if (!touch) return
      move(touch.clientX, touch.clientY, () => {
        if (event.cancelable) event.preventDefault()
      })
    }
    const touchEnd = () => finish(false)
    const touchCancel = () => finish(true)

    const mouseMove = (event: MouseEvent) => {
      move(event.clientX, event.clientY, () => event.preventDefault())
    }
    const detachMouse = () => {
      window.removeEventListener('mousemove', mouseMove)
      window.removeEventListener('mouseup', mouseUp)
    }
    const mouseUp = () => {
      detachMouse()
      finish(false)
    }
    const mouseDown = (event: MouseEvent) => {
      if (event.button !== 0 || isInsideHorizontalControl(event.target)) return
      begin(event.clientX, event.clientY)
      window.addEventListener('mousemove', mouseMove)
      window.addEventListener('mouseup', mouseUp)
    }

    element.addEventListener('touchstart', touchStart, { passive: true })
    element.addEventListener('touchmove', touchMove, { passive: false })
    element.addEventListener('touchend', touchEnd)
    element.addEventListener('touchcancel', touchCancel)
    element.addEventListener('mousedown', mouseDown)
    return () => {
      disposed = true
      element.removeEventListener('touchstart', touchStart)
      element.removeEventListener('touchmove', touchMove)
      element.removeEventListener('touchend', touchEnd)
      element.removeEventListener('touchcancel', touchCancel)
      element.removeEventListener('mousedown', mouseDown)
      detachMouse()
      clearSettle()
      releaseSwipes()
    }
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
