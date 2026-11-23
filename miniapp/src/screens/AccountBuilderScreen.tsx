/** Account + Builder screen (nested, Stage 3 part 2 P2.6, эталон 07-account-builder). */

import { useCallback, useEffect, useRef, useState } from 'react'
import type { AuthContext } from '../api'
import { AccountBrand, ErrorBox, Row, Sheet } from '../components/ui'
import { describeError } from '../errors'
import { formatDateFromMs, formatFeeRate, formatTime } from '../format'
import {
  DISCONNECT_CONFIRM_BODY,
  DISCONNECT_CONFIRM_TITLE,
  reasonCopy,
  stateCopy,
} from '../accountBuilder'
import { AGENT_EVIDENCE_EXPIRED_NOTE, TRANSPORT_STALE_WARNING } from '../systemStatus'
import type { AccountBuilderDTO } from '../types'
import { railSpeaks } from '../live'
import { MiniAppResources } from '../resources'
import { useLiveSnapshot, useResource, useScreenResources } from '../useResource'
import { strengthForMutation, useUnknownMutationResolver } from '../useMutation'
import { useAccountBuilderActions, type ReauthState } from '../useAccountBuilderActions'

type LoadState =
  | { kind: 'loading' }
  | { kind: 'ready'; dto: AccountBuilderDTO; transportStale: boolean; evidenceExpired: boolean }
  | { kind: 'error'; code: string }

const REAUTH_BUTTON_LABEL: Record<ReauthState['kind'], string> = {
  idle: 'Переавторизовать',
  preparing: 'Готовим данные…',
  signing: 'Ожидает подписи…',
  submitting: 'Подтверждаем…',
  failed: 'Переавторизовать',
}

export function AccountBuilderScreen({
  auth,
  accountMasked,
  environment,
  active = true,
  onNotConnected,
  resources: providedResources,
  foregroundSignal,
  setBackOverride,
}: {
  auth: AuthContext
  accountMasked?: string | null
  environment?: string | null
  active?: boolean
  onNotConnected: () => void
  resources?: MiniAppResources
  foregroundSignal?: number
  /** Nested-shell modal stack hook: visible confirmation Sheet handles Back first. */
  setBackOverride?: (handler: (() => boolean) | null) => void
}) {
  const [openedAt] = useState(() => Date.now())
  const [expiryReached, setExpiryReached] = useState(false)
  const resources = useScreenResources(providedResources, auth)
  const liveSnapshot = useLiveSnapshot(resources)
  const ownerMutationState = resources.mutationState('account-builder')
  const ownerActing = ownerMutationState !== null
  const ownerActive = ownerMutationState === 'active'
  const ownerUnknownReason = resources.mutationUnknownReason('account-builder')

  // P0-FE-LOCK: force strength='strong' when reauthorization outcome is unknown
  // so uncertainty resolves automatically even on a healthy live WebSocket.
  const { snapshot, refresh: refreshResource } = useResource({
    resources,
    key: 'accountBuilder',
    active,
    strength: strengthForMutation('weak', ownerUnknownReason === 'account-reauthorize'),
    foregroundSignal,
  })
  const resourceDto = snapshot.data
  const expired = Boolean(
    resourceDto?.agent_expires_at_ms &&
      (resourceDto.agent_expires_at_ms <= openedAt ||
        resourceDto.agent_expires_at_ms <= snapshot.receivedAt ||
        expiryReached),
  )
  const builderTransportUnhealthy =
    snapshot.error !== null || liveSnapshot.health === 'stale'
  const evidenceExpired = expired && resourceDto !== null
  const railOwnsOutage = railSpeaks(liveSnapshot, resourceDto !== null)
  const resourceTransportStale =
    resourceDto !== null && builderTransportUnhealthy && !railOwnsOutage && !evidenceExpired
  const load: LoadState = resourceDto
    ? {
        kind: 'ready',
        dto: resourceDto,
        transportStale: resourceTransportStale,
        evidenceExpired,
      }
    : snapshot.error
      ? { kind: 'error', code: snapshot.error }
      : { kind: 'loading' }

  useUnknownMutationResolver({
    resources,
    mutationKey: 'account-builder',
    snapshot,
    onlyReason: 'account-reauthorize',
  })

  const {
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
  } = useAccountBuilderActions({
    auth,
    environment,
    resources,
    resourceDto,
    ownerActing,
    ownerUnknownReason,
    refreshResource,
    onNotConnected,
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
    const expiresAt = resourceDto?.agent_expires_at_ms ?? null
    // oxlint-disable-next-line react/set-state-in-effect
    setExpiryReached(false)
    if (!expiresAt) return
    let timer: number | null = null
    const arm = () => {
      const remaining = expiresAt - Date.now()
      if (remaining <= 0) {
        setExpiryReached(true)
        return
      }
      timer = window.setTimeout(arm, Math.min(remaining, 2_147_483_647))
    }
    arm()
    return () => {
      if (timer !== null) window.clearTimeout(timer)
    }
  }, [resourceDto?.agent_expires_at_ms])

  const reproofedExpiry = useRef<number | null>(null)
  useEffect(() => {
    if (!expired || resourceDto === null) return
    const deadline = resourceDto.agent_expires_at_ms ?? null
    if (reproofedExpiry.current === deadline) return
    reproofedExpiry.current = deadline
    void refreshResource('weak').catch(() => {})
  }, [expired, refreshResource, resourceDto])

  const brand = <AccountBrand accountMasked={accountMasked} environment={environment} />

  if (load.kind === 'loading') {
    return (
      <div className="screen">
        {brand}
        <h1 className="h1" style={{ marginTop: 4 }}>
          Подключение Aster
        </h1>
        <div className="skeleton" style={{ minHeight: 148 }} aria-label="Загрузка аккаунта" />
        <div className="skeleton" style={{ minHeight: 64 }} aria-label="Загрузка проверки" />
        <div className="skeleton" style={{ minHeight: 220 }} />
      </div>
    )
  }

  if (load.kind === 'error') {
    const error = describeError(load.code)
    return (
      <div className="screen">
        {brand}
        <h1 className="h1" style={{ marginTop: 4 }}>
          Подключение Aster
        </h1>
        <ErrorBox title={error.title} hint={error.hint} code={load.code} />
      </div>
    )
  }

  const { dto, transportStale, evidenceExpired: expiredEvidence } = load
  const hero = transportStale
    ? { label: 'Данные устарели', tone: 'warning' as const }
    : expiredEvidence
      ? { label: 'Требуется проверка', tone: 'warning' as const }
      : stateCopy(dto.state)
  const canReauthorize = dto.remediation === 'reauthorize'
  const reauthBusy =
    reauth.kind === 'preparing' || reauth.kind === 'signing' || reauth.kind === 'submitting'

  return (
    <div className="screen">
      {brand}
      <h1 className="h1" style={{ marginTop: 4 }}>
        Подключение Aster
      </h1>

      <section className={`status-hero tone-${hero.tone}`} aria-live="polite">
        <div className="status-hero-state">{hero.label}</div>
        <div className="status-hero-reason">{reasonCopy(dto.reason)}</div>
        <span className={`dot ${hero.tone === 'muted' ? '' : hero.tone}`} aria-hidden />
      </section>

      {transportStale && (
        <div className="transport-stale" role="status">
          {TRANSPORT_STALE_WARNING}
        </div>
      )}

      {expiredEvidence && !transportStale && (
        <div className="stale-note" role="status">
          {AGENT_EVIDENCE_EXPIRED_NOTE}
        </div>
      )}

      <div className="kv-list" aria-label="Данные аккаунта">
        <Row label="Aster-аккаунт" value={dto.account_masked ?? '—'} />
        <Row label="Agent" value={dto.signer_masked ?? '—'} />
        {dto.identity_source === 'builder' ? (
          <>
            <Row label="Builder" value={dto.builder_name || '—'} />
            <Row label="Адрес Builder" value={dto.builder_address_masked ?? '—'} />
            <Row
              label="Комиссия Builder"
              value={dto.max_fee_rate ? formatFeeRate(dto.max_fee_rate) : '—'}
            />
          </>
        ) : (
          <Row label="Builder" value="Не используется" />
        )}
      </div>

      <div className="kv-list" aria-label="Разрешения Agent">
        <Row
          label="Торговля фьючерсами"
          value={dto.permission.can_perp_trade == null ? 'Не удалось проверить' : dto.permission.can_perp_trade ? 'Разрешена' : 'Запрещена'}
          valueClass={dto.permission.can_perp_trade === false ? 'tone-danger' : undefined}
        />
        <Row
          label="Вывод средств"
          value={dto.permission.can_withdraw == null ? 'Не удалось проверить' : dto.permission.can_withdraw ? 'Разрешён' : 'Запрещён'}
          valueClass={dto.permission.can_withdraw ? 'tone-danger' : undefined}
        />
        <Row
          label="Действует до"
          value={dto.agent_expires_at_ms ? formatDateFromMs(dto.agent_expires_at_ms) : 'Неизвестно'}
        />
        <Row
          label="Подтверждение Builder"
          value={
            dto.verified_at
              ? formatTime(dto.verified_at)
              : dto.state === 'not_applicable'
                ? 'Не требуется'
                : 'Нет подтверждения'
          }
        />
        {dto.last_check_at && <Row label="Последняя проверка" value={formatTime(dto.last_check_at)} />}
      </div>

      {fatalError && <ErrorBox title="Действие не выполнено" hint={describeError(fatalError).hint} code={fatalError} />}

      <div className="actions">
        <button
          type="button"
          className="btn btn-secondary"
          disabled={refreshing || reauthBusy || acting || ownerActive}
          onClick={() => void refresh()}
        >
          {refreshing ? 'Проверяем…' : 'Перепроверить разрешения'}
        </button>

        {canReauthorize && (
          <button
            type="button"
            className="btn btn-primary"
            disabled={reauthBusy || refreshing || acting || ownerActing}
            onClick={() => void startReauthorize()}
          >
            {REAUTH_BUTTON_LABEL[reauth.kind]}
          </button>
        )}
      </div>

      {reauth.kind === 'signing' && (
        <section className="info-box" aria-live="polite">
          <span>
            Подпишите обновление авторизации тем же кошельком. Новый Agent не создаётся, аккаунт
            останется на паузе.
          </span>
          <button
            type="button"
            className="btn btn-primary"
            disabled={ownerActing}
            onClick={() => void signReauthorize()}
          >
            Подписать в кошельке
          </button>
        </section>
      )}

      {reauth.kind === 'failed' && (
        <ErrorBox
          title="Переавторизация не выполнена"
          hint={describeError(reauth.code).hint}
          code={reauth.code}
        >
          <button
            type="button"
            className="btn btn-secondary"
            onClick={() => setReauth({ kind: 'idle' })}
          >
            Закрыть
          </button>
        </ErrorBox>
      )}

      <div className="actions actions-danger">
        <button
          type="button"
          className="btn btn-danger"
          disabled={acting || reauthBusy || ownerActing}
          onClick={() => void startDisconnect()}
        >
          {acting && !pendingDisconnect ? 'Готовим…' : 'Отключить аккаунт'}
        </button>
      </div>

      {pendingDisconnect && (
        <Sheet
          title={DISCONNECT_CONFIRM_TITLE}
          body={DISCONNECT_CONFIRM_BODY}
          onClose={() => {
            if (!acting) setPendingDisconnect(null)
          }}
        >
          <button
            type="button"
            className="btn btn-danger"
            disabled={acting || ownerActing}
            onClick={() => void confirmDisconnect()}
          >
            {acting || ownerActing ? 'Отключаем…' : 'Подтвердить отключение'}
          </button>
          <button
            type="button"
            className="btn btn-secondary"
            onClick={() => setPendingDisconnect(null)}
            disabled={acting}
          >
            Отмена
          </button>
        </Sheet>
      )}
    </div>
  )
}
