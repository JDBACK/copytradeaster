import { useCallback, useEffect, useRef, useState } from 'react'
import { DISCONNECT_CONFIRM_BODY, DISCONNECT_CONFIRM_TITLE, reasonCopy, stateCopy } from '../accountBuilder'
import type { AuthContext } from '../api'
import { ErrorBox, Row, ScreenFrame, Sheet } from '../components/ui'
import { describeError } from '../errors'
import { formatDateFromMs, formatFeeRate, formatTime } from '../format'
import type { MiniAppResources } from '../resources'
import { AGENT_EVIDENCE_EXPIRED_NOTE, TRANSPORT_STALE_WARNING } from '../systemStatus'
import { useAccountBuilderActions, type ReauthState } from '../useAccountBuilderActions'
import { useUnknownMutationResolver } from '../useMutation'
import { useResourceScreen, useScreenResources } from '../useResource'

const REAUTH_LABEL: Record<ReauthState['kind'], string> = {
  idle: 'Переавторизовать', preparing: 'Готовим данные…', signing: 'Ожидает подписи…',
  submitting: 'Подтверждаем…', failed: 'Переавторизовать',
}
const LOADING_SKELETONS = [
  { height: 148, label: 'Загрузка аккаунта' },
  { height: 64, label: 'Загрузка проверки' },
  { height: 220 },
]
const permText = (val: boolean | null | undefined, yes: string, no: string) =>
  val == null ? 'Не удалось проверить' : val ? yes : no

export function AccountBuilderScreen({
  auth, accountMasked, environment, active = true, onNotConnected,
  resources: providedResources, foregroundSignal, setBackOverride,
}: {
  auth: AuthContext; accountMasked?: string | null; environment?: string | null; active?: boolean
  onNotConnected: () => void; resources?: MiniAppResources; foregroundSignal?: number
  setBackOverride?: (handler: (() => boolean) | null) => void
}) {
  const [openedAt] = useState(() => Date.now())
  const [expiryReached, setExpiryReached] = useState(false)
  const resources = useScreenResources(providedResources, auth)
  const ownerState = resources.mutationState('account-builder')
  const ownerActing = ownerState !== null
  const ownerActive = ownerState === 'active'
  const ownerUnknownReason = resources.mutationUnknownReason('account-builder')

  const { snapshot, refresh: refreshResource, transportUnhealthy, railOwnsOutage } = useResourceScreen({
    resources, key: 'accountBuilder', active, strength: 'weak',
    forceStrong: ownerUnknownReason === 'account-reauthorize', foregroundSignal,
  })
  const dto = snapshot.data
  const expired = Boolean(
    dto?.agent_expires_at_ms &&
      (dto.agent_expires_at_ms <= openedAt || dto.agent_expires_at_ms <= snapshot.receivedAt || expiryReached),
  )
  const evidenceExpired = expired && dto !== null
  const transportStale = dto !== null && transportUnhealthy && !railOwnsOutage && !evidenceExpired

  useUnknownMutationResolver({ resources, mutationKey: 'account-builder', snapshot, onlyReason: 'account-reauthorize' })

  const {
    refreshing, reauth, setReauth, pendingDisconnect, setPendingDisconnect,
    acting, fatalError, refresh, startReauthorize, signReauthorize, startDisconnect, confirmDisconnect,
  } = useAccountBuilderActions({
    auth, environment, resources, resourceDto: dto, ownerActing, ownerUnknownReason, refreshResource, onNotConnected,
  })

  const closeDisconnectSheetFromBack = useCallback(() => {
    if (pendingDisconnect === null) return false
    setPendingDisconnect(null)
    return true
  }, [pendingDisconnect, setPendingDisconnect])

  useEffect(() => {
    setBackOverride?.(pendingDisconnect ? closeDisconnectSheetFromBack : null)
    return () => setBackOverride?.(null)
  }, [closeDisconnectSheetFromBack, pendingDisconnect, setBackOverride])

  useEffect(() => {
    const expiresAt = dto?.agent_expires_at_ms ?? null
    // oxlint-disable-next-line react/set-state-in-effect
    setExpiryReached(false)
    if (!expiresAt) return
    let timer: number | null = null
    const arm = () => {
      const remaining = expiresAt - Date.now()
      if (remaining <= 0) { setExpiryReached(true); return }
      timer = window.setTimeout(arm, Math.min(remaining, 2_147_483_647))
    }
    arm()
    return () => { if (timer !== null) window.clearTimeout(timer) }
  }, [dto?.agent_expires_at_ms])

  const reproofedExpiry = useRef<number | null>(null)
  useEffect(() => {
    if (!expired || !dto) return
    const deadline = dto.agent_expires_at_ms ?? null
    if (reproofedExpiry.current === deadline) return
    reproofedExpiry.current = deadline
    void refreshResource('weak').catch(() => {})
  }, [expired, refreshResource, dto])

  if (!dto) {
    return (
      <ScreenFrame
        title="Подключение Aster" accountMasked={accountMasked} environment={environment}
        loading={!snapshot.error} skeletons={LOADING_SKELETONS} error={snapshot.error} showErrorCode
      />
    )
  }

  const hero = transportStale
    ? { label: 'Данные устарели', tone: 'warning' as const }
    : evidenceExpired
      ? { label: 'Требуется проверка', tone: 'warning' as const }
      : stateCopy(dto.state)
  const reauthBusy = reauth.kind === 'preparing' || reauth.kind === 'signing' || reauth.kind === 'submitting'
  const accountRows: Array<[string, string]> = [
    ['Aster-аккаунт', dto.account_masked ?? '—'],
    ['Agent', dto.signer_masked ?? '—'],
    ...(dto.identity_source === 'builder'
      ? [
          ['Builder', dto.builder_name || '—'],
          ['Адрес Builder', dto.builder_address_masked ?? '—'],
          ['Комиссия Builder', dto.max_fee_rate ? formatFeeRate(dto.max_fee_rate) : '—'],
        ] as Array<[string, string]>
      : [['Builder', 'Не используется'] as [string, string]]),
  ]
  const permRows: Array<[string, string, string?]> = [
    ['Торговля фьючерсами', permText(dto.permission.can_perp_trade, 'Разрешена', 'Запрещена'), dto.permission.can_perp_trade === false ? 'tone-danger' : undefined],
    ['Вывод средств', permText(dto.permission.can_withdraw, 'Разрешён', 'Запрещён'), dto.permission.can_withdraw ? 'tone-danger' : undefined],
    ['Действует до', dto.agent_expires_at_ms ? formatDateFromMs(dto.agent_expires_at_ms) : 'Неизвестно'],
    ['Подтверждение Builder', dto.verified_at ? formatTime(dto.verified_at) : dto.state === 'not_applicable' ? 'Не требуется' : 'Нет подтверждения'],
    ...(dto.last_check_at ? [['Последняя проверка', formatTime(dto.last_check_at)] as [string, string]] : []),
  ]

  return (
    <ScreenFrame title="Подключение Aster" accountMasked={accountMasked} environment={environment}>
      <section className={`status-hero tone-${hero.tone}`} aria-live="polite">
        <div className="status-hero-state">{hero.label}</div>
        <div className="status-hero-reason">{reasonCopy(dto.reason)}</div>
        <span className={`dot ${hero.tone === 'muted' ? '' : hero.tone}`} aria-hidden />
      </section>
      {transportStale && <div className="transport-stale" role="status">{TRANSPORT_STALE_WARNING}</div>}
      {evidenceExpired && !transportStale && <div className="stale-note" role="status">{AGENT_EVIDENCE_EXPIRED_NOTE}</div>}
      <div className="kv-list" aria-label="Данные аккаунта">
        {accountRows.map(([label, value]) => <Row key={label} label={label} value={value} />)}
      </div>
      <div className="kv-list" aria-label="Разрешения Agent">
        {permRows.map(([label, value, valueClass]) => <Row key={label} label={label} value={value} valueClass={valueClass} />)}
      </div>
      {fatalError && <ErrorBox title="Действие не выполнено" hint={describeError(fatalError).hint} code={fatalError} />}
      <div className="actions">
        <button type="button" className="btn btn-secondary" disabled={refreshing || reauthBusy || acting || ownerActive} onClick={() => void refresh()}>
          {refreshing ? 'Проверяем…' : 'Перепроверить разрешения'}
        </button>
        {dto.remediation === 'reauthorize' && (
          <button type="button" className="btn btn-primary" disabled={reauthBusy || refreshing || acting || ownerActing} onClick={() => void startReauthorize()}>
            {REAUTH_LABEL[reauth.kind]}
          </button>
        )}
      </div>
      {reauth.kind === 'signing' && (
        <section className="info-box" aria-live="polite">
          <span>Подпишите обновление авторизации тем же кошельком. Новый Agent не создаётся, аккаунт останется на паузе.</span>
          <button type="button" className="btn btn-primary" disabled={ownerActing} onClick={() => void signReauthorize()}>Подписать в кошельке</button>
        </section>
      )}
      {reauth.kind === 'failed' && (
        <ErrorBox title="Переавторизация не выполнена" hint={describeError(reauth.code).hint} code={reauth.code}>
          <button type="button" className="btn btn-secondary" onClick={() => setReauth({ kind: 'idle' })}>Закрыть</button>
        </ErrorBox>
      )}
      <div className="actions actions-danger">
        <button type="button" className="btn btn-danger" disabled={acting || reauthBusy || ownerActing} onClick={() => void startDisconnect()}>
          {acting && !pendingDisconnect ? 'Готовим…' : 'Отключить аккаунт'}
        </button>
      </div>
      {pendingDisconnect && (
        <Sheet title={DISCONNECT_CONFIRM_TITLE} body={DISCONNECT_CONFIRM_BODY} onClose={() => { if (!acting) setPendingDisconnect(null) }}>
          <button type="button" className="btn btn-danger" disabled={acting || ownerActing} onClick={() => void confirmDisconnect()}>
            {acting || ownerActing ? 'Отключаем…' : 'Подтвердить отключение'}
          </button>
          <button type="button" className="btn btn-secondary" onClick={() => setPendingDisconnect(null)} disabled={acting}>Отмена</button>
        </Sheet>
      )}
    </ScreenFrame>
  )
}
