import { useCallback, useRef, useState } from 'react'
import { api, ApiError, errorCodeOf, type AuthContext } from './api'
import { isAccountBuilderVerified } from './accountBuilder'
import type { MutationUnknownReason } from './mutationLocks'
import type { MiniAppResources } from './resources'
import { hapticImpact, hapticNotify } from './telegram'
import type { AccountBuilderDTO, BuilderPrepareDTO, ConfirmationDTO } from './types'
import { resolveWalletAdapter, validateApproveAgentTypedData, type WalletAdapter } from './wallet'

export type ReauthState =
  | { kind: 'idle' } | { kind: 'preparing' } | { kind: 'signing'; prepare: BuilderPrepareDTO }
  | { kind: 'submitting' } | { kind: 'failed'; code: string }

export function useAccountBuilderActions({
  auth, environment, resources, resourceDto, ownerActing, ownerUnknownReason, refreshResource, onNotConnected,
}: {
  auth: AuthContext; environment?: string | null; resources: MiniAppResources
  resourceDto: AccountBuilderDTO | null; ownerActing: boolean
  ownerUnknownReason: MutationUnknownReason | null
  refreshResource: (strength?: 'weak' | 'strong') => Promise<AccountBuilderDTO | null>
  onNotConnected: () => void
}) {
  const [refreshing, setRefreshing] = useState(false)
  const [reauth, setReauth] = useState<ReauthState>({ kind: 'idle' })
  const [pendingDisconnect, setPendingDisconnect] = useState<ConfirmationDTO | null>(null)
  const [acting, setActing] = useState(false)
  const [fatalError, setFatalError] = useState<string | null>(null)
  const adapterRef = useRef<WalletAdapter | null>(null)

  const reportApi = useCallback((event: string, err: unknown) => {
    if (err instanceof ApiError) void api.clientLog(auth, { level: 'error', event, code: err.code }).catch(() => {})
  }, [auth])

  const withAccountLock = useCallback(async (fn: () => Promise<void>) => {
    const release = resources.acquireMutation('account-builder')
    if (!release) return
    try { await fn() } finally { release() }
  }, [resources])

  const refresh = useCallback(async () => {
    if (!resourceDto || refreshing) return
    hapticImpact('light')
    setRefreshing(true)
    try {
      if (ownerUnknownReason === 'account-disconnect') {
        const session = await api.session(auth)
        resources.resolveUnknownMutation('account-builder')
        if (!session.account_connected && session.connection_state !== 'connected') onNotConnected()
        return
      }
      await refreshResource('strong')
      if (ownerUnknownReason === 'account-reauthorize') resources.resolveUnknownMutation('account-builder')
      resources.invalidate(['dashboard', 'status'])
    } catch (err) {
      if (resources.handleInvalidSessionError(err) || (err instanceof ApiError && err.code === 'aborted')) return
      hapticNotify('error')
    } finally { setRefreshing(false) }
  }, [auth, onNotConnected, ownerUnknownReason, refreshResource, refreshing, resourceDto, resources])

  const startReauthorize = useCallback(async () => {
    if (!resourceDto || resourceDto.remediation !== 'reauthorize') return
    await withAccountLock(async () => {
      if (reauth.kind === 'preparing' || reauth.kind === 'signing' || reauth.kind === 'submitting') return
      hapticImpact('medium')
      setReauth({ kind: 'preparing' })
      try {
        const wallet = await resolveWalletAdapter(adapterRef)
        await wallet.switchToRegistrationChain()
        const addr = await wallet.connect()
        const prepare = await api.reauthorizePrepare(auth)
        if (!prepare.pending_id || !prepare.eip712) throw new ApiError(0, 'invalid_response', 'Некорректный ответ сервера.')
        // SEC-09: verify connected wallet matches message.User and all WYSIWYS invariants.
        validateApproveAgentTypedData(prepare.eip712, addr, prepare, environment)
        setReauth({ kind: 'signing', prepare })
      } catch (err) {
        if (resources.handleInvalidSessionError(err)) return
        hapticNotify('error')
        reportApi('reauthorize_prepare_failed', err)
        setReauth({ kind: 'failed', code: errorCodeOf(err) })
      }
    })
  }, [auth, environment, reauth.kind, reportApi, resourceDto, resources, withAccountLock])

  const signReauthorize = useCallback(async () => {
    if (reauth.kind !== 'signing') return
    await withAccountLock(async () => {
      const { prepare } = reauth
      if (!prepare.pending_id || !prepare.eip712) return
      hapticImpact('medium')
      setReauth({ kind: 'submitting' })
      try {
        const wallet = await resolveWalletAdapter(adapterRef)
        const address = await wallet.connect()
        // SEC-09: re-verify wallet address + typedData immediately before eth_signTypedData_v4.
        validateApproveAgentTypedData(prepare.eip712, address, prepare, environment)
        await api.reauthorizeSubmit(auth, prepare.pending_id, await wallet.signTypedData(address, prepare.eip712))
        resources.invalidate(['accountBuilder', 'dashboard', 'status'])
        try {
          await resources.refreshCurrent('accountBuilder', 'strong')
        } catch (verifyErr) {
          if (resources.handleInvalidSessionError(verifyErr)) return
          resources.markMutationUnknown('account-builder', 'account-reauthorize')
          setReauth({ kind: 'failed', code: errorCodeOf(verifyErr) })
          return
        }
        hapticNotify('success')
        setReauth({ kind: 'idle' })
      } catch (err) {
        if (resources.handleInvalidSessionError(err)) return
        const code = errorCodeOf(err)
        if (code === 'network_error' || code === 'timeout_error') {
          try {
            resources.invalidate(['accountBuilder'])
            if (isAccountBuilderVerified(await resources.refreshCurrent('accountBuilder', 'strong'))) {
              resources.invalidate(['dashboard', 'status'])
              hapticNotify('success')
              setReauth({ kind: 'idle' })
              return
            }
          } catch (verifyErr) {
            if (resources.handleInvalidSessionError(verifyErr)) return
            resources.markMutationUnknown('account-builder', 'account-reauthorize')
          }
        }
        hapticNotify('error')
        reportApi('reauthorize_submit_failed', err)
        setReauth({ kind: 'failed', code })
      }
    })
  }, [auth, environment, reauth, reportApi, resources, withAccountLock])

  const startDisconnect = useCallback(async () => {
    if (acting || pendingDisconnect) return
    await withAccountLock(async () => {
      hapticImpact('medium')
      setActing(true)
      setFatalError(null)
      try { setPendingDisconnect(await api.beginConfirmation(auth, 'disconnect')) }
      catch (err) {
        if (resources.handleInvalidSessionError(err)) return
        hapticNotify('error')
        setFatalError(errorCodeOf(err))
      } finally { setActing(false) }
    })
  }, [acting, auth, pendingDisconnect, resources, withAccountLock])

  const confirmDisconnect = useCallback(async () => {
    if (!pendingDisconnect || acting || ownerActing) return
    await withAccountLock(async () => {
      hapticImpact('medium')
      setActing(true)
      try {
        await api.confirmConfirmation(auth, pendingDisconnect)
        hapticNotify('success')
        setPendingDisconnect(null)
        onNotConnected()
      } catch (err) {
        setPendingDisconnect(null)
        if (resources.handleInvalidSessionError(err)) return
        const code = errorCodeOf(err)
        if (code === 'network_error' || code === 'timeout_error') {
          try {
            const session = await api.session(auth)
            if (!session.account_connected && session.connection_state !== 'connected') {
              hapticNotify('success')
              onNotConnected()
              return
            }
          } catch (verifyErr) {
            if (resources.handleInvalidSessionError(verifyErr)) return
            resources.markMutationUnknown('account-builder', 'account-disconnect')
          }
        }
        hapticNotify('error')
        setFatalError(code)
      } finally { setActing(false) }
    })
  }, [acting, auth, onNotConnected, ownerActing, pendingDisconnect, resources, withAccountLock])

  return {
    refreshing, reauth, setReauth, pendingDisconnect, setPendingDisconnect,
    acting, fatalError, refresh, startReauthorize, signReauthorize, startDisconnect, confirmDisconnect,
  }
}
