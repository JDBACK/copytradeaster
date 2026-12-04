import { useCallback, useEffect, useLayoutEffect, useRef, useState, type RefObject } from 'react'
import { currentNested, initialRoute, popNested, pushNested, selectTab, type NestedScreen, type RootTab } from './navigation'
import type { MiniAppResources } from './resources'
import { hapticImpact, setBackButton } from './telegram'

export type LeaveIntent = { kind: 'back' } | { kind: 'tab'; tab: RootTab } | null

const FOCUSABLE_SELECTOR =
  'button:not([disabled]), a[href], input:not([disabled]), select:not([disabled]), textarea:not([disabled]), [tabindex]:not([tabindex="-1"])'
const nestedFocusables = () =>
  Array.from(document.querySelector('[data-nested-surface]')?.querySelectorAll<HTMLElement>(FOCUSABLE_SELECTOR) ?? [])

export function useShellNavigation(
  resources: MiniAppResources,
  launchRef: string | null,
  contentRef: RefObject<HTMLDivElement | null>,
) {
  const [route, setRoute] = useState(() =>
    launchRef ? { tab: 'positions' as const, nested: [{ kind: 'trade-detail' as const, tradeRef: launchRef }] } : initialRoute(),
  )
  const nested = currentNested(route)
  const [visited, setVisited] = useState<ReadonlySet<RootTab>>(() => new Set<RootTab>([launchRef ? 'positions' : initialRoute().tab]))
  const [warmReady, setWarmReady] = useState(false)
  const handleHomeReady = useCallback(() => setWarmReady(true), [])
  const [activityInvalidation, setActivityInvalidation] = useState(0)
  const handleHomeMutated = useCallback(() => { resources.history.invalidate(); setActivityInvalidation((v) => v + 1) }, [resources])
  const [foregroundSignal, setForegroundSignal] = useState(0)
  const lastForegroundAt = useRef(0)
  const nestedScrollTops = useRef(new Map<string, number>())
  const nestedFocusTargets = useRef(new Map<string, { element: HTMLElement | null; idx: number | null }>())
  const nestedEntryKeys = useRef<string[]>(launchRef ? ['launch-detail'] : [])
  const [renderEntryKeys, setRenderEntryKeys] = useState<string[]>(() => (launchRef ? ['launch-detail'] : []))
  const nextNestedEntryId = useRef(0)
  const [riskDirty, setRiskDirty] = useState(false)
  const [leaveIntent, setLeaveIntent] = useState<LeaveIntent>(null)
  const nestedBackOverrideRef = useRef<(() => boolean) | null>(null)
  const setNestedBackOverride = useCallback((h: (() => boolean) | null) => { nestedBackOverrideRef.current = h }, [])
  const [rootBackOverride, setRootBackOverrideState] = useState<(() => boolean) | null>(null)
  const setRootBackOverride = useCallback((h: (() => boolean) | null) => { setRootBackOverrideState(() => h) }, [])
  const scrollTops = useRef<Record<RootTab, number>>({ home: 0, positions: 0, activity: 0, settings: 0 })

  useEffect(() => {
    const ac = new AbortController()
    const foreground = () => {
      if (document.visibilityState !== 'visible') return
      const now = Date.now()
      if (now - lastForegroundAt.current < 100) return
      lastForegroundAt.current = now
      setForegroundSignal((v) => v + 1)
    }
    window.addEventListener('focus', foreground, { signal: ac.signal })
    document.addEventListener('visibilitychange', foreground, { signal: ac.signal })
    return () => ac.abort()
  }, [])

  const saveCurrentScroll = useCallback((tab: RootTab) => {
    const el = contentRef.current
    if (!el) return
    const key = nestedEntryKeys.current.at(-1) ?? null
    if (key) nestedScrollTops.current.set(key, el.scrollTop)
    else scrollTops.current[tab] = el.scrollTop
  }, [contentRef])

  const isRiskLeaveBlocked = useCallback(
    () => nested?.kind === 'risk' && riskDirty && !resources.mutationLocked('risk'),
    [nested, resources, riskDirty],
  )

  const commitBack = useCallback(() => {
    const key = nestedEntryKeys.current.at(-1) ?? null
    const target = key ? nestedFocusTargets.current.get(key) ?? null : null
    const returnsToNested = nestedEntryKeys.current.length > 1
    if (key) {
      nestedEntryKeys.current.pop()
      setRenderEntryKeys([...nestedEntryKeys.current])
      nestedScrollTops.current.delete(key)
      nestedFocusTargets.current.delete(key)
    }
    setRiskDirty(false)
    setRoute((c) => popNested(c))
    window.requestAnimationFrame(() => {
      if (target?.element?.isConnected) { target.element.focus(); return }
      if (returnsToNested && target?.idx != null) nestedFocusables()[target.idx]?.focus()
    })
  }, [])

  const requestBack = useCallback(() => {
    if (leaveIntent) { setLeaveIntent(null); return }
    if (!nested && rootBackOverride?.()) return
    if (nestedBackOverrideRef.current?.()) return
    if (isRiskLeaveBlocked()) { setLeaveIntent({ kind: 'back' }); return }
    if (nested) commitBack()
  }, [commitBack, isRiskLeaveBlocked, leaveIntent, nested, rootBackOverride])

  useEffect(() => {
    if (nested || rootBackOverride) setBackButton(true, requestBack)
    else setBackButton(false)
    return () => setBackButton(false)
  }, [nested, requestBack, rootBackOverride])

  const commitTab = useCallback((tab: RootTab) => {
    if (route.nested.length === 0) saveCurrentScroll(route.tab)
    for (const key of nestedEntryKeys.current) {
      nestedScrollTops.current.delete(key)
      nestedFocusTargets.current.delete(key)
    }
    nestedEntryKeys.current = []
    setRenderEntryKeys([])
    setRoute((c) => selectTab(c, tab))
    setVisited((prev) => (prev.has(tab) ? prev : new Set([...prev, tab])))
    hapticImpact('light')
  }, [route.nested.length, route.tab, saveCurrentScroll])

  const handleTab = useCallback((tab: RootTab) => {
    if (isRiskLeaveBlocked()) { setLeaveIntent({ kind: 'tab', tab }); return }
    commitTab(tab)
  }, [commitTab, isRiskLeaveBlocked])

  const openNested = useCallback((screen: NestedScreen) => {
    saveCurrentScroll(route.tab)
    const nextKey = `${route.tab}:nested-${++nextNestedEntryId.current}`
    nestedEntryKeys.current.push(nextKey)
    setRenderEntryKeys([...nestedEntryKeys.current])
    const activeEl = document.activeElement instanceof HTMLElement ? document.activeElement : null
    nestedFocusTargets.current.set(nextKey, {
      element: activeEl,
      idx: activeEl && route.nested.length > 0 ? nestedFocusables().indexOf(activeEl) : null,
    })
    setRoute(pushNested(route, screen))
  }, [route, saveCurrentScroll])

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
    el.scrollTop = key ? (nestedScrollTops.current.get(key) ?? 0) : (scrollTops.current[route.tab] ?? 0)
  }, [contentRef, route])

  return {
    route, nested, visited, warmReady, handleHomeReady,
    activityInvalidation, handleHomeMutated, foregroundSignal, renderEntryKeys,
    setRiskDirty, leaveIntent, setLeaveIntent, confirmLeave,
    setNestedBackOverride, setRootBackOverride, handleTab, openNested,
  }
}
