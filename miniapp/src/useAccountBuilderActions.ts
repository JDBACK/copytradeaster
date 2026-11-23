/** Imperative action hook for AccountBuilderScreen (re-verify, EIP-712
 * reauthorize with SEC-09 validation, and confirmed disconnect). */

import { useCallback, useRef, useState } from 'react'
import { api, ApiError, type AuthContext } from './api'
import { isAccountBuilderVerified } from './accountBuilder'
import type { MutationUnknownReason } from './mutationLocks'
import type { MiniAppResources } from './resources'
import { hapticImpact, hapticNotify } from './telegram'
import type { AccountBuilderDTO, BuilderPrepareDTO, ConfirmationDTO } from './types'
import {
  resolveWalletAdapter,
  validateApproveAgentTypedData,
  WalletError,
  type WalletAdapter,
} from './wallet'

export type ReauthState =
  | { kind: 'idle' }
  | { kind: 'preparing' }
  | { kind: 'signing'; prepare: BuilderPrepareDTO }
  | { kind: 'submitting' }
  | { kind: 'failed'; code: string }

export function useAccountBuilderActions({
  auth,
  environment,
  resources,
  resourceDto,
  ownerActing,
  ownerUnknownReason,
  refreshResource,
  onNotConnected,
}: {
  auth: AuthContext
  environment?: string | null
  resources: MiniAppResources
  resourceDto: AccountBuilderDTO | null
  ownerActing: boolean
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

  const reportApi = useCallback(
    (event: string, err: ApiError) => {
      void api.clientLog(auth, { level: 'error', event, code: err.code }).catch(() => {})
    },
    [auth],
  )

  const refresh = useCallback(async () => {
    if (!resourceDto || refreshing) return
    hapticImpact('light')
    setRefreshing(true)
    try {
      if (ownerUnknownReason === 'account-disconnect') {
        const session = await api.session(auth)
        if (!session.account_connected && session.connection_state !== 'connected') {
          resources.resolveUnknownMutation('account-builder')
          onNotConnected()
          return
        }
        resources.resolveUnknownMutation('account-builder')
        return
      }
      await refreshResource('strong')
      if (ownerUnknownReason === 'account-reauthorize') {
        resources.resolveUnknownMutation('account-builder')
      }
      resources.invalidate(['dashboard', 'status'])
    } catch (err) {
      if (resources.handleInvalidSessionError(err)) return
      if (err instanceof ApiError && err.code === 'aborted') return
      hapticNotify('error')
    } finally {
      setRefreshing(false)
    }
  }, [auth, onNotConnected, ownerUnknownReason, refreshResource, refreshing, resourceDto, resources])

  const startReauthorize = useCallback(async () => {
    if (!resourceDto || resourceDto.remediation !== 'reauthorize') return
    const release = resources.acquireMutation('account-builder')
    if (!release) return
    if (reauth.kind === 'preparing' || reauth.kind === 'signing' || reauth.kind === 'submitting') {
      release()
      return
    }
    hapticImpact('medium')
    setReauth({ kind: 'preparing' })
    try {
      const wallet = await resolveWalletAdapter(adapterRef)
      await wallet.switchToRegistrationChain()
      const connectedAddress = await wallet.connect()
      const prepare = await api.reauthorizePrepare(auth)
      if (!prepare.pending_id || !prepare.eip712) {
        throw new ApiError(0, 'invalid_response', 'Некорректный ответ сервера.')
      }
      // SEC-09: verify connected wallet matches message.User and all WYSIWYS invariants.
      validateApproveAgentTypedData(prepare.eip712, connectedAddress, prepare, environment)
      setReauth({ kind: 'signing', prepare })
    } catch (err) {
      if (resources.handleInvalidSessionError(err)) return
      hapticNotify('error')
      const code =
        err instanceof ApiError ? err.code : err instanceof WalletError ? err.code : 'network_error'
      if (err instanceof ApiError) reportApi('reauthorize_prepare_failed', err)
      setReauth({ kind: 'failed', code })
    } finally {
      release()
    }
  }, [auth, environment, resourceDto, reauth.kind, reportApi, resources])

  const signReauthorize = useCallback(async () => {
    if (reauth.kind !== 'signing') return
    const release = resources.acquireMutation('account-builder')
    if (!release) return
    const { prepare } = reauth
    if (!prepare.pending_id || !prepare.eip712) {
      release()
      return
    }
    hapticImpact('medium')
    setReauth({ kind: 'submitting' })
    try {
      const wallet = await resolveWalletAdapter(adapterRef)
      const address = await wallet.connect()
      // SEC-09: re-verify wallet address + typedData immediately before eth_signTypedData_v4.
      validateApproveAgentTypedData(prepare.eip712, address, prepare, environment)
      const signature = await wallet.signTypedData(address, prepare.eip712)
      await api.reauthorizeSubmit(auth, prepare.pending_id, signature)
      resources.invalidate(['accountBuilder', 'dashboard', 'status'])
      try {
        await resources.refreshCurrent('accountBuilder', 'strong')
      } catch (verifyErr) {
        if (resources.handleInvalidSessionError(verifyErr)) return
        resources.markMutationUnknown('account-builder', 'account-reauthorize')
        setReauth({
          kind: 'failed',
          code: verifyErr instanceof ApiError ? verifyErr.code : 'network_error',
        })
        return
      }
      hapticNotify('success')
      setReauth({ kind: 'idle' })
    } catch (err) {
      if (resources.handleInvalidSessionError(err)) return
      const code =
        err instanceof ApiError ? err.code : err instanceof WalletError ? err.code : 'network_error'
      if (code === 'network_error' || code === 'timeout_error') {
        try {
          resources.invalidate(['accountBuilder'])
          const current = await resources.refreshCurrent('accountBuilder', 'strong')
          if (isAccountBuilderVerified(current)) {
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
      if (err instanceof ApiError) reportApi('reauthorize_submit_failed', err)
      setReauth({ kind: 'failed', code })
    } finally {
      release()
    }
  }, [auth, environment, reauth, reportApi, resources])

  const startDisconnect = useCallback(async () => {
    if (acting || pendingDisconnect) return
    const release = resources.acquireMutation('account-builder')
    if (!release) return
    hapticImpact('medium')
    setActing(true)
    setFatalError(null)
    try {
      const pending = await api.beginConfirmation(auth, 'disconnect')
      setPendingDisconnect(pending)
    } catch (err) {
      if (resources.handleInvalidSessionError(err)) return
      hapticNotify('error')
      setFatalError(err instanceof ApiError ? err.code : 'network_error')
    } finally {
      setActing(false)
      release()
    }
  }, [acting, auth, pendingDisconnect, resources])

  const confirmDisconnect = useCallback(async () => {
    if (!pendingDisconnect || acting || ownerActing) return
    const release = resources.acquireMutation('account-builder')
    if (!release) return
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
      const code = err instanceof ApiError ? err.code : 'network_error'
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
    } finally {
      setActing(false)
      release()
    }
  }, [acting, auth, onNotConnected, ownerActing, pendingDisconnect, resources])

  return {
    refreshing,
    reauth,
    setReauth,
    pendingDisconnect,
    setPendingDisconnect,
    acting,
    fatalError,
    refresh,
    startReauthorize,
    signReauthorize,
    startDisconnect,
    confirmDisconnect,
  }
}
