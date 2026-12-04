import { useCallback, useEffect, useMemo, useRef, useState } from 'react'
import { api, ApiError, isAuthError, type AuthContext } from './api'
import { AppShell } from './components/AppShell'
import { MiniAppResources } from './resources'
import { ResourceScopeContext } from './resourceScopeContext'
import { BuilderAttemptRecovery } from './screens/BuilderAttemptRecovery'
import { BuilderWizard } from './screens/BuilderWizard'
import { SessionGate, type GateState } from './screens/SessionGate'
import { SuccessScreen } from './screens/SuccessScreen'
import { sessionDestination, type SessionDestination } from './session'
import { initData, isTelegram, launchTradeRef, setupTelegram } from './telegram'
import type { BuilderOnboardedDTO, MiniAppSessionDTO } from './types'

type Phase =
  | { kind: 'gate'; state: GateState }
  | { kind: 'wizard' }
  | { kind: 'attempt_recovery' }
  | { kind: 'success'; result: BuilderOnboardedDTO }
  | { kind: 'home' }

const DESTINATION_PHASE: Record<SessionDestination, Phase> = {
  runtime_recovery: { kind: 'gate', state: 'recovery_required' },
  attempt_recovery: { kind: 'attempt_recovery' },
  home: { kind: 'home' },
  wizard: { kind: 'wizard' },
  pending: { kind: 'gate', state: 'pending' },
  rejected: { kind: 'gate', state: 'rejected' },
  invalid: { kind: 'gate', state: 'invalid' },
}

const DEV_USER_ID = Number((import.meta.env.VITE_DEV_USER_ID as string | undefined)?.trim() || 0)

export default function App() {
  const [launchRef] = useState(launchTradeRef)
  const [environment, setEnvironment] = useState<string | null>(null)
  const [phase, setPhase] = useState<Phase>({ kind: 'gate', state: 'loading' })
  const [devMode] = useState(() => !isTelegram() && Boolean(DEV_USER_ID))
  const [gateError, setGateError] = useState<string | undefined>()
  const [isRecovering, setIsRecovering] = useState(false)
  const [accountMasked, setAccountMasked] = useState<string | null>(null)
  const [resources, setResources] = useState<MiniAppResources | null>(null)
  const resourcesRef = useRef<MiniAppResources | null>(null)
  const scopeGenRef = useRef(0)
  const lastIdRef = useRef<{ userId: number; environment: string } | null>(null)
  const sessionInFlightRef = useRef<Promise<void> | null>(null)
  const loadSessionRef = useRef<() => Promise<void>>(async () => {})
  const disposeOnUnmountRef = useRef(false)
  const auth: AuthContext = useMemo(() => {
    const signed = initData()
    return signed ? { initData: signed } : { initData: '', devUserId: DEV_USER_ID || undefined }
  }, [])

  const disposeResources = useCallback(() => {
    resourcesRef.current?.dispose()
    resourcesRef.current = null
    setResources(null)
  }, [])

  const handleInvalidSession = useCallback(() => {
    disposeResources()
    setPhase({ kind: 'gate', state: 'invalid' })
  }, [disposeResources])

  const handleLiveRevoked = useCallback(() => {
    disposeResources()
    void loadSessionRef.current()
  }, [disposeResources])

  const openResourceScope = useCallback(({ userId, environment: env }: { userId: number; environment: string }) => {
    resourcesRef.current?.dispose()
    const next = new MiniAppResources(auth, `${userId}:${env}:session-${++scopeGenRef.current}`, handleInvalidSession, handleLiveRevoked)
    next.startLive()
    resourcesRef.current = next
    setResources(next)
    return next
  }, [auth, handleLiveRevoked, handleInvalidSession])

  const handleNotConnected = useCallback(() => {
    disposeResources()
    setPhase({ kind: 'wizard' })
  }, [disposeResources])

  const routeSession = useCallback((session: MiniAppSessionDTO) => {
    setGateError(undefined)
    setEnvironment(session.environment)
    lastIdRef.current = { userId: session.user_id, environment: session.environment }
    if (session.account_masked) setAccountMasked(session.account_masked)
    const dest = sessionDestination(session)
    if (dest === 'home') openResourceScope({ userId: session.user_id, environment: session.environment })
    else disposeResources()
    setPhase(DESTINATION_PHASE[dest] ?? { kind: 'gate', state: 'invalid' })
  }, [disposeResources, openResourceScope])

  const loadSession = useCallback(async () => {
    if (sessionInFlightRef.current) return sessionInFlightRef.current
    if (!isTelegram() && !DEV_USER_ID) { setPhase({ kind: 'gate', state: 'invalid' }); return }
    const run = (async () => {
      setGateError(undefined)
      try { routeSession(await api.session(auth)) }
      catch (err: unknown) {
        if (isAuthError(err)) setPhase({ kind: 'gate', state: 'invalid' })
        else { setGateError(err instanceof ApiError ? err.message : 'Произошла непредвиденная ошибка.'); setPhase({ kind: 'gate', state: 'error' }) }
      }
    })()
    sessionInFlightRef.current = run
    try { await run } finally { if (sessionInFlightRef.current === run) sessionInFlightRef.current = null }
  }, [auth, routeSession])

  useEffect(() => { loadSessionRef.current = loadSession }, [loadSession])

  const handleConnected = useCallback((result: BuilderOnboardedDTO) => {
    if (result.account_masked) setAccountMasked(result.account_masked)
    if (lastIdRef.current) openResourceScope(lastIdRef.current)
    setPhase({ kind: 'success', result })
  }, [openResourceScope])

  const handleAlreadyConnected = useCallback(() => { void loadSession() }, [loadSession])

  const handleRecover = useCallback(async () => {
    setIsRecovering(true)
    setGateError(undefined)
    try { routeSession(await api.builderRecover(auth)) }
    catch (err: unknown) {
      if (isAuthError(err)) { handleInvalidSession(); return }
      setGateError(err instanceof ApiError ? err.message : 'Не удалось восстановить запуск. Попробуйте снова.')
    } finally { setIsRecovering(false) }
  }, [auth, handleInvalidSession, routeSession])

  useEffect(() => {
    setupTelegram()
    // oxlint-disable-next-line react/set-state-in-effect
    void loadSession()
  }, [loadSession])

  useEffect(() => {
    disposeOnUnmountRef.current = false
    return () => {
      disposeOnUnmountRef.current = true
      // Defer disposal one microtask so React 19 StrictMode remounts cancel it.
      queueMicrotask(() => { if (disposeOnUnmountRef.current) { resourcesRef.current?.dispose(); resourcesRef.current = null } })
    }
  }, [])

  const devBanner = devMode ? (
    <div className="dev-banner" role="note">DEV-режим: пользователь {auth.devUserId}, сессия без подписи Telegram</div>
  ) : undefined

  return (
    <>
      {phase.kind !== 'home' && devBanner}
      {phase.kind === 'gate' && (
        <SessionGate
          state={phase.state} environment={environment} errorMessage={gateError}
          onRetry={() => void loadSession()} onRecover={() => void handleRecover()} isRecovering={isRecovering}
        />
      )}
      {phase.kind === 'wizard' && (
        <BuilderWizard
          auth={auth} environment={environment} onConnected={handleConnected}
          onAlreadyConnected={handleAlreadyConnected} onInvalidSession={handleInvalidSession}
        />
      )}
      {phase.kind === 'attempt_recovery' && (
        <BuilderAttemptRecovery auth={auth} environment={environment} onConnected={handleConnected} onInvalidSession={handleInvalidSession} />
      )}
      {phase.kind === 'success' && (
        <SuccessScreen
          result={phase.result} environment={environment}
          onHome={() => { if (resourcesRef.current) setPhase({ kind: 'home' }); else void loadSession() }}
        />
      )}
      {phase.kind === 'home' && resources && (
        <ResourceScopeContext.Provider value={resources}>
          <AppShell
            auth={auth} resources={resources} banner={devBanner} launchRef={launchRef}
            environment={environment} accountMasked={accountMasked} onNotConnected={handleNotConnected}
          />
        </ResourceScopeContext.Provider>
      )}
    </>
  )
}
