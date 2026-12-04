import { useLayoutEffect, useReducer, useRef, useState } from 'react'
import { api, ApiError, errorCodeOf, isAuthError, type AuthContext } from '../api'
import { Check, ErrorBox, Row, ScreenFrame, TrustRail } from '../components/ui'
import { describeError } from '../errors'
import { formatDateFromMs, formatFeeRate } from '../format'
import { hapticImpact, hapticNotify, setClosingConfirmation } from '../telegram'
import type { BuilderOnboardedDTO } from '../types'
import {
  maskEvmAddress, REGISTRATION_CHAIN_ID, resolveWalletAdapter,
  validateApproveAgentTypedData, walletConnectProjectId, type WalletAdapter,
} from '../wallet'
import { initialWizardState, railIndex, wizardReducer, type WizardEvent, type WizardState } from '../wizard'

export function BuilderWizard({ auth, environment, onConnected, onAlreadyConnected, onInvalidSession }: {
  auth: AuthContext; environment?: string | null; onConnected: (result: BuilderOnboardedDTO) => void
  onAlreadyConnected?: () => void; onInvalidSession?: () => void
}) {
  const [state, dispatch] = useReducer(wizardReducer, initialWizardState)
  const [busyMessage, setBusyMessage] = useState<string | null>(null)
  const [pendingVerification, setPendingVerification] = useState(false)
  const adapterRef = useRef<WalletAdapter | null>(null)
  const busyRef = useRef(false)
  const railDone = state.step === 'sync' ? 3 : railIndex(state.step)

  function handleStepError(
    event: string, err: unknown, fallbackCode: string,
    failType: 'preparation_failed' | 'signing_failed' | 'submit_failed',
  ) {
    if (isAuthError(err)) { onInvalidSession?.(); return }
    hapticNotify('error')
    const code = errorCodeOf(err, fallbackCode)
    const status = err instanceof ApiError ? err.status : 0
    void api.clientLog(auth, { level: 'error', event, code }).catch(() => {})
    if (code === 'approval_status_unknown' || (failType === 'submit_failed' && (code === 'timeout_error' || code === 'network_error'))) setPendingVerification(true)
    else if (code === 'approval_expired' || code === 'approval_unknown' || code === 'approval_signature_required') setPendingVerification(false)
    if (failType === 'signing_failed') dispatch({ type: 'signing_failed', code })
    else dispatch({ type: failType, code, status })
  }

  useLayoutEffect(() => {
    setClosingConfirmation(state.step === 'review' || state.step === 'signing')
    return () => setClosingConfirmation(false)
  }, [state.step])

  async function connectWallet() {
    if (busyRef.current) return
    busyRef.current = true
    hapticImpact('light')
    setBusyMessage('Подключаем кошелёк…')
    dispatch({ type: 'connecting' })
    try {
      const wallet = await resolveWalletAdapter(adapterRef)
      const address = await wallet.connect()
      dispatch({ type: 'wallet_connected', address })
      setBusyMessage('Готовим данные авторизации…')
      dispatch({ type: 'preparing' })
      try {
        await wallet.switchToRegistrationChain()
        const dto = await api.builderPrepare(auth, address)
        if (dto.already_connected) { hapticNotify('success'); onAlreadyConnected?.(); return }
        if (!dto.pending_id || !dto.eip712) throw new ApiError(0, 'invalid_response', 'Некорректный ответ сервера.')
        // SEC-09 WYSIWYS check before presenting review terms.
        validateApproveAgentTypedData(dto.eip712, address, dto, environment)
        setPendingVerification(false)
        hapticImpact('medium')
        dispatch({ type: 'prepared', prepare: dto, address })
      } catch (err) {
        handleStepError('prepare_failed', err, 'network_error', 'preparation_failed')
      }
    } catch (err) {
      handleStepError('wallet_connect_failed', err, 'wallet_unavailable', 'preparation_failed')
    } finally {
      setBusyMessage(null)
      busyRef.current = false
    }
  }

  async function sign() {
    if (busyRef.current || !state.prepare?.pending_id || !state.address) return
    busyRef.current = true
    hapticImpact('medium')
    dispatch({ type: 'signing' })
    setBusyMessage('Ждём подпись в кошельке…')
    let signature = ''
    let wallet: WalletAdapter | null = null
    try {
      wallet = await resolveWalletAdapter(adapterRef)
      // SEC-09 WYSIWYS guard right before eth_signTypedData_v4.
      validateApproveAgentTypedData(state.prepare.eip712, state.address, state.prepare, environment)
      signature = await wallet.signTypedData(state.address, state.prepare.eip712)
    } catch (err) {
      handleStepError('sign_failed', err, 'wallet_unavailable', 'signing_failed')
      setBusyMessage(null)
      busyRef.current = false
      return
    }
    dispatch({ type: 'signed', signature })
    setBusyMessage('Проверяем Agent и Builder на Aster…')
    try {
      const result = await api.builderSubmit(auth, state.prepare.pending_id, signature, { timeoutMs: 45_000 })
      hapticNotify('success')
      void wallet?.disconnect?.().catch(() => {})
      onConnected(result)
    } catch (err) {
      handleStepError('submit_failed', err, 'network_error', 'submit_failed')
    } finally {
      setBusyMessage(null)
      busyRef.current = false
    }
  }

  async function resumePendingAttempt() {
    if (busyRef.current) return
    busyRef.current = true
    hapticImpact('medium')
    dispatch({ type: 'signed', signature: '' })
    setBusyMessage('Проверяем Agent и Builder на Aster…')
    try {
      const result = await api.builderResumeAttempt(auth, { timeoutMs: 45_000 })
      hapticNotify('success')
      setPendingVerification(false)
      onConnected(result)
    } catch (err) {
      handleStepError('resume_attempt_failed', err, 'network_error', 'submit_failed')
    } finally {
      setBusyMessage(null)
      busyRef.current = false
    }
  }

  const error = state.errorCode ? describeError(state.errorCode) : null
  const prepare = state.prepare
  const builderRows: Array<[string, string]> = prepare ? [
    ['Builder', prepare.builder_name || '—'],
    ['Адрес Builder', prepare.builder_masked ?? '—'],
    ['Комиссия Builder', prepare.max_fee_rate ? formatFeeRate(prepare.max_fee_rate) : 'Условия не получены'],
    ['Действует до', formatDateFromMs(prepare.agent_expires_at_ms ?? 0)],
  ] : []

  return (
    <ScreenFrame environment={environment}>
      <h1 className="h1">Подключение Aster</h1>
      <TrustRail active={railIndex(state.step)} doneCount={railDone} />
      {error && (
        <ErrorBox title={error.title} hint={error.hint} code={state.errorCode ?? undefined}>
          {state.step === 'wallet' && state.errorCode !== 'owner_conflict' && (
            <button type="button" className="linklike" onClick={() => { setPendingVerification(false); dispatch({ type: 'restart' }) }}>Начать заново</button>
          )}
          {state.step === 'review' && !pendingVerification && (
            <button type="button" className="linklike" onClick={() => dispatch({ type: 'dismiss_error' })}>Понятно</button>
          )}
        </ErrorBox>
      )}
      {state.step === 'wallet' && <WalletStep busy={state.busy} busyMessage={busyMessage} address={state.address} onConnect={connectWallet} />}
      {prepare && state.step !== 'wallet' && (
        <>
          <section className="panel">
            <div className="h2">Разрешения Agent</div>
            <Row
              label={<><Check ok={prepare.can_perp_trade === true} /> Торговля фьючерсами</>}
              value={prepare.can_perp_trade == null ? 'Не удалось проверить' : prepare.can_perp_trade ? 'Включена' : 'Выключена'}
            />
            <Row
              label={<><Check ok={prepare.can_withdraw === false} /> Вывод средств</>}
              value={prepare.can_withdraw == null ? 'Не удалось проверить' : prepare.can_withdraw ? 'Включён' : 'Запрещён'}
              valueClass={prepare.can_withdraw ? 'tone-danger' : undefined}
            />
            <Row label="Кошелёк" value={prepare.user_masked ?? '—'} />
            <Row label="Agent" value={prepare.agent_masked ?? '—'} />
          </section>
          <section className="panel">
            <div className="h2">Builder и комиссия</div>
            {builderRows.map(([label, value]) => <Row key={label} label={label} value={value} />)}
          </section>
          {state.step === 'review' && (
            <div className="btn-stack">
              {pendingVerification ? (
                <>
                  <button type="button" className="btn btn-primary" disabled={state.busy} onClick={() => void resumePendingAttempt()}>
                    {busyMessage ?? 'Повторить проверку'}
                  </button>
                  <p className="lede" style={{ textAlign: 'center' }}>Подпись уже отправлена — повторно подписывать в кошельке не нужно.</p>
                </>
              ) : (
                <>
                  <button
                    type="button" className="btn btn-primary"
                    disabled={state.busy || !prepare.max_fee_rate || prepare.can_perp_trade !== true || prepare.can_withdraw !== false}
                    onClick={sign}
                  >
                    {busyMessage ?? 'Подписать авторизацию'}
                  </button>
                  <p className="lede" style={{ textAlign: 'center' }}>
                    Одна подпись в кошельке подтверждает Agent и Builder. Основной ключ не покидает кошелёк. Подпись идёт в сети BSC (сеть {REGISTRATION_CHAIN_ID}).
                  </p>
                </>
              )}
            </div>
          )}
          {state.step === 'signing' && <div className="info-box">Подпишите запрос в кошельке — он ждёт подтверждения.</div>}
          {state.step === 'sync' && <div className="info-box">Проверяем Agent и Builder на Aster, читаем баланс, позиции и ордера. Обычно это несколько секунд.</div>}
        </>
      )}
      <p className="footer-note">Основной приватный ключ остаётся в вашем кошельке и никогда не передаётся сервису.</p>
    </ScreenFrame>
  )
}

function WalletStep({ busy, busyMessage, address, onConnect }: {
  busy: boolean; busyMessage: string | null; address: string | null; onConnect: () => void
}) {
  const showNoWallet = !((window as { ethereum?: unknown }).ethereum) && !walletConnectProjectId()
  return (
    <>
      <section className="panel">
        <div className="h2">Подключите основной кошелёк</div>
        <p className="lede">Для безопасной авторизации Agent и Builder на бирже Aster без передачи приватного ключа.</p>
        <Row label="Сеть подписи" value={`BNB Smart Chain (${REGISTRATION_CHAIN_ID})`} />
        <Row label="Комиссия Builder" value={address ? 'На следующем шаге' : 'Покажем после подключения'} />
      </section>
      {address && <div className="info-box">Кошелёк подключен: <span className="num">{maskEvmAddress(address)}</span>. Нажмите «Продолжить», чтобы получить данные авторизации.</div>}
      <div className="btn-stack">
        <button type="button" className="btn btn-primary" disabled={busy} onClick={onConnect}>{busyMessage ?? (address ? 'Продолжить' : 'Подключить кошелёк')}</button>
      </div>
      {showNoWallet && <div className="info-box">В этом окружении не найден EVM-кошелёк. Откройте мини-ап в браузере с MetaMask, либо из Telegram — подключение через WalletConnect появится, когда будет указан проект.</div>}
    </>
  )
}

export type { WizardState, WizardEvent }
