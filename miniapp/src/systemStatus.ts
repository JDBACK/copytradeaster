/** Pure System Status view-model (Stage 3 part 2, P2.5).
 *
 * Maps the authoritative backend StatusDTO into row values shown on the
 * System Status screen.  Nothing here invents facts: health comes only from
 * `dto.state`, and an unknown runtime remediation value is never executable. */

import { isBuilderVerified } from './accountBuilder'
import { formatTime } from './format'
import {
  formatAge,
  type LabeledTone,
  type StatusTone,
  type TrustItem,
} from './statusTones'
import { TRUST_STEP } from './trustSteps'
import type {
  AsterState,
  CopyState,
  PermissionsState,
  StatusDTO,
  StatusReason,
  StatusRemediation,
  StatusState,
  SystemState,
} from './types'

export { formatAge, type StatusTone }
export type StatusValue = LabeledTone
export type StatusTrustItem = TrustItem

const UNKNOWN_STATUS: StatusValue = { label: 'Неизвестно', tone: 'muted' }

const OVERALL_MAP: Record<StatusState, StatusValue> = {
  ready: { label: 'Всё работает', tone: 'success' },
  stale: { label: 'Данные устарели', tone: 'warning' },
  degraded: { label: 'Требуется проверка', tone: 'warning' },
  blocked: { label: 'Требуется действие', tone: 'danger' },
}

const SYSTEM_ROW_MAP: Partial<Record<SystemState, StatusValue>> = {
  ready: { label: 'Работает', tone: 'success' },
  stale: { label: 'Данные устарели', tone: 'warning' },
  degraded: { label: 'Требует проверки', tone: 'warning' },
}

const COPY_ROW_MAP: Record<CopyState, StatusValue> = {
  active: { label: 'Включено', tone: 'success' },
  paused: { label: 'На паузе', tone: 'warning' },
  degraded: { label: 'Требует проверки', tone: 'warning' },
  blocked: { label: 'Остановлено', tone: 'danger' },
  empty: { label: 'Не подключено', tone: 'muted' },
}

const ASTER_ROW_MAP: Partial<Record<AsterState, StatusValue>> = {
  ok: { label: 'Подключён', tone: 'success' },
  stale: { label: 'Данные устарели', tone: 'warning' },
  blocked: { label: 'Недоступен', tone: 'danger' },
}

const PERMISSIONS_ROW_MAP: Partial<Record<PermissionsState, StatusValue>> = {
  valid: { label: 'Подтверждены', tone: 'success' },
  stale: { label: 'Проверены ранее', tone: 'muted' },
  blocked: { label: 'Отклонены', tone: 'danger' },
}

const REASON_COPY_MAP: Record<StatusReason, string | null> = {
  none: null,
  account_not_connected: 'Счёт подписчика не подключён.',
  account_disconnected: 'Счёт отключён. Подключите его заново, чтобы продолжить.',
  system_not_ready: 'Система пока не готова.',
  system_stale: 'Данные системы устарели.',
  system_degraded: 'Система требует проверки.',
  aster_unavailable: 'Aster временно не отвечает. Показаны последние сохранённые данные.',
  snapshot_missing: 'Снимок позиций пока не получен.',
  snapshot_stale: 'Снимок позиций устарел.',
  permission_unavailable: 'Права подключения пока не проверены.',
  permission_stale: 'Проверка прав устарела.',
  permission_invalid: 'Права подключения отклонены. Продолжите в чате с ботом.',
  copy_blocked: 'Копирование заблокировано. Продолжите в чате с ботом.',
  copy_degraded: 'Копирование требует проверки.',
}

/** Overall health block: only backend `state=ready` reads healthy. */
export function overallValue(state: StatusState | undefined): StatusValue {
  return (state && OVERALL_MAP[state]) || UNKNOWN_STATUS
}

export function systemRowValue(state: SystemState | undefined): StatusValue {
  return (state && SYSTEM_ROW_MAP[state]) || UNKNOWN_STATUS
}

export function copyRowValue(state: CopyState | undefined): StatusValue {
  return (state && COPY_ROW_MAP[state]) || UNKNOWN_STATUS
}

export function asterRowValue(state: AsterState | undefined): StatusValue {
  return (state && ASTER_ROW_MAP[state]) || UNKNOWN_STATUS
}

export function permissionsRowValue(state: PermissionsState | undefined): StatusValue {
  return (state && PERMISSIONS_ROW_MAP[state]) || { label: 'Не проверены', tone: 'muted' }
}

/** Backend evidence TTL for a signed permission check (service.py). */
const PERMISSION_EVIDENCE_TTL_S = 60

/** Does the app have to re-prove permissions on open? */
export function needsPermissionReproof(dto: {
  permissions_state: PermissionsState
  age_seconds?: number | null
}): boolean {
  if (dto.permissions_state !== 'valid') return true
  const age = dto.age_seconds
  if (typeof age !== 'number' || !Number.isFinite(age)) return true
  return age > PERMISSION_EVIDENCE_TTL_S
}

export function positionsRowValue(count: number | null | undefined): StatusValue {
  if (typeof count !== 'number' || !Number.isFinite(count)) {
    return { label: '—', tone: 'muted' }
  }
  return { label: String(count), tone: 'muted' }
}

export function lastCheckRowValue(
  lastCheckAt: string | null | undefined,
  ageSeconds: number | null | undefined,
): StatusValue {
  if (!lastCheckAt) return { label: 'Не проверялось', tone: 'muted' }
  return { label: `${formatTime(lastCheckAt)} · ${formatAge(ageSeconds)}`, tone: 'muted' }
}

/** Typed reason copy; null means no banner (fresh `none`). */
export function reasonCopy(reason: StatusReason | undefined): string | null {
  if (!reason) return null
  return REASON_COPY_MAP[reason] ?? null
}

/** Closed remediation mapping: unknown runtime values never execute. */
export function remediationOf(
  remediation: StatusRemediation | string | null | undefined,
): StatusRemediation | null {
  if (remediation === 'refresh' || remediation === 'open_bot') return remediation
  return null
}

/** Trust rail over StatusDTO evidence (Кошелёк -> Agent -> Builder -> Сверка). */
export function statusTrust(dto: StatusDTO): StatusTrustItem[] {
  return [
    { key: 'wallet', label: TRUST_STEP.wallet, done: Boolean(dto.account_masked) },
    {
      key: 'agent',
      label: TRUST_STEP.agent,
      done: Boolean(dto.signer_masked) && dto.permissions_state === 'valid',
    },
    { key: 'builder', label: TRUST_STEP.builder, done: isBuilderVerified(dto) },
    { key: 'sync', label: TRUST_STEP.sync, done: dto.state === 'ready' },
  ]
}

/** Marker shown when the transport failed but a previous DTO stays on screen. */
export const TRANSPORT_STALE_WARNING =
  'Связь с сервером потеряна. Показаны последние полученные данные.'

/** Marker for our own verification deadline passing, not a transport failure. */
export const AGENT_EVIDENCE_EXPIRED_NOTE = 'Срок подтверждения истёк — проверяем заново.'
