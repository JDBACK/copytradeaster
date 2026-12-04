import { useCallback, useEffect, useRef, useState } from 'react'
import { api, ApiError, errorCodeOf, isAuthError, type AuthContext } from '../api'
import { RefreshArcIcon } from '../components/icons'
import { AccountBrand, ErrorBox, TrustRail } from '../components/ui'
import { describeError } from '../errors'
import { hapticNotify } from '../telegram'
import type { BuilderOnboardedDTO } from '../types'

type RecoveryState = { kind: 'loading' } | { kind: 'error'; code: string }

export function BuilderAttemptRecovery({ auth, environment, onConnected, onInvalidSession }: {
  auth: AuthContext; environment?: string | null
  onConnected: (result: BuilderOnboardedDTO) => void; onInvalidSession?: () => void
}) {
  const [state, setState] = useState<RecoveryState>({ kind: 'loading' })
  const controllerRef = useRef<AbortController | null>(null)
  const onConnectedRef = useRef(onConnected)
  const onInvalidSessionRef = useRef(onInvalidSession)
  useEffect(() => { onConnectedRef.current = onConnected }, [onConnected])
  useEffect(() => { onInvalidSessionRef.current = onInvalidSession }, [onInvalidSession])

  const startRecovery = useCallback(() => {
    controllerRef.current?.abort()
    const controller = new AbortController()
    controllerRef.current = controller
    const { signal } = controller
    setState({ kind: 'loading' })
    void (async () => {
      try {
        const result = await api.builderResumeAttempt(auth, { timeoutMs: 45_000, signal })
        if (signal.aborted) return
        hapticNotify('success')
        onConnectedRef.current(result)
      } catch (err) {
        if (signal.aborted || (err instanceof ApiError && err.code === 'aborted')) return
        if (isAuthError(err)) { onInvalidSessionRef.current?.(); return }
        const code = errorCodeOf(err)
        hapticNotify('error')
        void api.clientLog(auth, { level: 'error', event: 'attempt_recovery_failed', code })
        setState({ kind: 'error', code })
      }
    })()
  }, [auth])

  useEffect(() => {
    // oxlint-disable-next-line react/set-state-in-effect
    startRecovery()
    return () => { controllerRef.current?.abort(); controllerRef.current = null }
  }, [startRecovery])

  const errorCopy = state.kind === 'error' ? describeError(state.code) : null

  return (
    <div className="screen">
      <AccountBrand environment={environment} />
      <TrustRail active={2} doneCount={2} />
      <section className="panel state-card" aria-live="polite" aria-busy={state.kind === 'loading'}>
        <div className="state-icon" aria-hidden><RefreshArcIcon /></div>
        <h1 className="h1" style={{ margin: 0 }}>Проверяем авторизацию</h1>
        <p className="lede">Подпись уже отправлена. Проверяем Agent на Aster — кошелёк повторно не потребуется.</p>
      </section>
      {errorCopy && (
        <>
          <ErrorBox title={errorCopy.title} hint={errorCopy.hint} code={state.kind === 'error' ? state.code : undefined} />
          <button type="button" className="btn btn-primary" onClick={startRecovery}>Повторить проверку</button>
        </>
      )}
    </div>
  )
}
