/** Navigation, scroll/focus restoration, dirty-leave guard and Telegram
 * BackButton orchestration for AppShell. */

import { useCallback, useEffect, useLayoutEffect, useRef, useState, type RefObject } from 'react'
import {
  currentNested,
  initialRoute,
  popNested,
  pushNested,
  selectTab,
  type NestedScreen,
  type RootTab,
} from './navigation'
import type { MiniAppResources } from './resources'
import { hapticImpact, setBackButton } from './telegram'

export type LeaveIntent = { kind: 'back' } | { kind: 'tab'; tab: RootTab } | null

function nestedFocusableElements(): HTMLElement[] {
  const surface = document.querySelector('[data-nested-surface]')
  if (!surface) return []
  return Array.from(
    surface.querySelectorAll<HTMLElement>(
      'button:not([disabled]), a[href], input:not([disabled]), select:not([disabled]), textarea:not([disabled]), [tabindex]:not([tabindex="-1"])',
    ),
  )
}

export function useShellNavigation(
  resources: MiniAppResources,
  launchRef: string | null,
  contentRef: RefObject<HTMLDivElement | null>,
) {
  const [route, setRoute] = useState(() =>
    launchRef
      ? { tab: 'positions' as const, nested: [{ kind: 'trade-detail' as const, tradeRef: launchRef }] }
      : initialRoute(),
  )
  const nested = currentNested(route)
  const [visited, setVisited] = useState<ReadonlySet<RootTab>>(
    () => new Set<RootTab>([launchRef ? 'positions' : initialRoute().tab]),
  )
  const [warmReady, setWarmReady] = useState(false)
  const handleHomeReady = useCallback(() => setWarmReady(true), [])
  const [activityInvalidation, setActivityInvalidation] = useState(0)
  const handleHomeMutated = useCallback(() => {
    resources.history.invalidate()
    setActivityInvalidation((value) => value + 1)
  }, [resources])
  const [foregroundSignal, setForegroundSignal] = useState(0)
  const lastForegroundAt = useRef(0)
  const nestedScrollTops = useRef(new Map<string, number>())
  const nestedFocusTargets = useRef(
    new Map<string, { element: HTMLElement | null; nestedFocusableIndex: number | null }>(),
  )
  const nestedEntryKeys = useRef<string[]>(launchRef ? ['launch-detail'] : [])
  const [renderEntryKeys, setRenderEntryKeys] = useState<string[]>(() =>
    launchRef ? ['launch-detail'] : [],
  )
  const nextNestedEntryId = useRef(0)
  const [riskDirty, setRiskDirty] = useState(false)
  const [leaveIntent, setLeaveIntent] = useState<LeaveIntent>(null)
  const nestedBackOverrideRef = useRef<(() => boolean) | null>(null)
  const setNestedBackOverride = useCallback((handler: (() => boolean) | null) => {
    nestedBackOverrideRef.current = handler
  }, [])
  const [rootBackOverride, setRootBackOverrideState] = useState<(() => boolean) | null>(null)
  const setRootBackOverride = useCallback((handler: (() => boolean) | null) => {
    setRootBackOverrideState(() => handler)
  }, [])
  const scrollTops = useRef<Record<RootTab, number>>({
    home: 0,
    positions: 0,
    activity: 0,
    settings: 0,
  })

  useEffect(() => {
    const foreground = () => {
      if (document.visibilityState !== 'visible') return
      const now = Date.now()
      if (now - lastForegroundAt.current < 100) return
      lastForegroundAt.current = now
      setForegroundSignal((value) => value + 1)
    }
    window.addEventListener('focus', foreground)
    document.addEventListener('visibilitychange', foreground)
    return () => {
      window.removeEventListener('focus', foreground)
      document.removeEventListener('visibilitychange', foreground)
    }
  }, [])

  const commitBack = useCallback(() => {
    const currentKey = nestedEntryKeys.current.at(-1) ?? null
    const el = contentRef.current
    if (currentKey && el) nestedScrollTops.current.set(currentKey, el.scrollTop)
    const focusTarget = currentKey ? nestedFocusTargets.current.get(currentKey) ?? null : null
    const returnsToNested = nestedEntryKeys.current.length > 1
    if (currentKey) {
      nestedEntryKeys.current.pop()
      setRenderEntryKeys([...nestedEntryKeys.current])
      nestedScrollTops.current.delete(currentKey)
      nestedFocusTargets.current.delete(currentKey)
    }
    setRiskDirty(false)
    setRoute((current) => popNested(current))
    window.requestAnimationFrame(() => {
      if (focusTarget?.element?.isConnected) {
        focusTarget.element.focus()
        return
      }
      const nestedFocusableIndex = focusTarget?.nestedFocusableIndex ?? null
      if (returnsToNested && nestedFocusableIndex !== null) {
        nestedFocusableElements()[nestedFocusableIndex]?.focus()
      }
    })
  }, [contentRef])

  const requestBack = useCallback(() => {
    if (leaveIntent) {
      setLeaveIntent(null)
      return
    }
    if (!nested && rootBackOverride?.()) return
    if (nestedBackOverrideRef.current?.()) return
    if (nested?.kind === 'risk' && riskDirty && !resources.mutationLocked('risk')) {
      setLeaveIntent({ kind: 'back' })
      return
    }
    if (nested) commitBack()
  }, [commitBack, leaveIntent, nested, resources, riskDirty, rootBackOverride])

  useEffect(() => {
    if (nested || rootBackOverride) setBackButton(true, requestBack)
    else setBackButton(false)
    return () => setBackButton(false)
  }, [nested, requestBack, rootBackOverride])

  const commitTab = useCallback(
    (tab: RootTab) => {
      if (route.nested.length === 0) {
        const el = contentRef.current
        if (el) scrollTops.current[route.tab] = el.scrollTop
      }
      for (const key of nestedEntryKeys.current) {
        nestedScrollTops.current.delete(key)
        nestedFocusTargets.current.delete(key)
      }
      nestedEntryKeys.current = []
      setRenderEntryKeys([])
      setRoute((current) => selectTab(current, tab))
      setVisited((prev) => (prev.has(tab) ? prev : new Set([...prev, tab])))
      hapticImpact('light')
    },
    [contentRef, route.tab, route.nested.length],
  )

  const handleTab = useCallback(
    (tab: RootTab) => {
      if (nested?.kind === 'risk' && riskDirty && !resources.mutationLocked('risk')) {
        setLeaveIntent({ kind: 'tab', tab })
        return
      }
      commitTab(tab)
    },
    [commitTab, nested, resources, riskDirty],
  )

  const openNested = useCallback(
    (screen: NestedScreen) => {
      const el = contentRef.current
      const currentKey = nestedEntryKeys.current.at(-1) ?? null
      if (el) {
        if (currentKey) nestedScrollTops.current.set(currentKey, el.scrollTop)
        else scrollTops.current[route.tab] = el.scrollTop
      }
      const nextRoute = pushNested(route, screen)
      const nextKey = `${route.tab}:nested-${++nextNestedEntryId.current}`
      nestedEntryKeys.current.push(nextKey)
      setRenderEntryKeys([...nestedEntryKeys.current])
      const activeElement = document.activeElement instanceof HTMLElement ? document.activeElement : null
      const currentNestedFocusables = route.nested.length > 0 ? nestedFocusableElements() : []
      nestedFocusTargets.current.set(nextKey, {
        element: activeElement,
        nestedFocusableIndex:
          activeElement && route.nested.length > 0
            ? currentNestedFocusables.indexOf(activeElement)
            : null,
      })
      setRoute(nextRoute)
    },
    [contentRef, route],
  )

  const confirmLeave = useCallback(() => {
    if (!leaveIntent) return
    const intent = leaveIntent
    setLeaveIntent(null)
    setRiskDirty(false)
    if (intent.kind === 'back') commitBack()
    else commitTab(intent.tab)
  }, [commitBack, commitTab, leaveIntent])

  useLayoutEffect(() => {
    const el = contentRef.current
    if (!el) return
    const key = nestedEntryKeys.current.at(-1) ?? null
    el.scrollTop = key
      ? (nestedScrollTops.current.get(key) ?? 0)
      : (scrollTops.current[route.tab] ?? 0)
  }, [contentRef, route])

  return {
    route,
    nested,
    visited,
    warmReady,
    handleHomeReady,
    activityInvalidation,
    handleHomeMutated,
    foregroundSignal,
    renderEntryKeys,
    setRiskDirty,
    leaveIntent,
    setLeaveIntent,
    confirmLeave,
    setNestedBackOverride,
    setRootBackOverride,
    handleTab,
    openNested,
  }
}
