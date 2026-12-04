import { isBuilderVerified } from './accountBuilder'
import { formatTime } from './format'
import { formatAge, type LabeledTone, type StatusTone, type TrustItem } from './statusTones'
import { TRUST_STEP } from './trustSteps'
import type {
  AsterState, CopyState, PermissionsState, StatusDTO, StatusReason,
  StatusRemediation, StatusState, SystemState,
} from './types'

export { formatAge, type StatusTone }
export type StatusValue = LabeledTone
export type StatusTrustItem = TrustItem

const UNKNOWN_STATUS: StatusValue = { label: 'Неизвестно', tone: 'muted' }
const UNCHECKED_PERMISSIONS: StatusValue = { label: 'Не проверены', tone: 'muted' }
const PERMISSION_EVIDENCE_TTL_S = 60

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

const lookupValue = <K extends string>(
  map: Partial<Record<K, StatusValue>>,
  key: K | undefined,
  fallback: StatusValue = UNKNOWN_STATUS,
): StatusValue => (key && map[key]) || fallback

export const overallValue = (state: StatusState | undefined): StatusValue => lookupValue(OVERALL_MAP, state)
export const systemRowValue = (state: SystemState | undefined): StatusValue => lookupValue(SYSTEM_ROW_MAP, state)
export const copyRowValue = (state: CopyState | undefined): StatusValue => lookupValue(COPY_ROW_MAP, state)
export const asterRowValue = (state: AsterState | undefined): StatusValue => lookupValue(ASTER_ROW_MAP, state)
export const permissionsRowValue = (state: PermissionsState | undefined): StatusValue =>
  lookupValue(PERMISSIONS_ROW_MAP, state, UNCHECKED_PERMISSIONS)

export function needsPermissionReproof(dto: {
  permissions_state: PermissionsState
  age_seconds?: number | null
}): boolean {
  if (dto.permissions_state !== 'valid') return true
  return typeof dto.age_seconds !== 'number' || !Number.isFinite(dto.age_seconds) || dto.age_seconds > PERMISSION_EVIDENCE_TTL_S
}

export function positionsRowValue(count: number | null | undefined): StatusValue {
  return { label: typeof count === 'number' && Number.isFinite(count) ? String(count) : '—', tone: 'muted' }
}

export function lastCheckRowValue(
  lastCheckAt: string | null | undefined,
  ageSeconds: number | null | undefined,
): StatusValue {
  if (!lastCheckAt) return { label: 'Не проверялось', tone: 'muted' }
  return { label: `${formatTime(lastCheckAt)} · ${formatAge(ageSeconds)}`, tone: 'muted' }
}

export const reasonCopy = (reason: StatusReason | undefined): string | null =>
  reason ? (REASON_COPY_MAP[reason] ?? null) : null

export function remediationOf(remediation: StatusRemediation | string | null | undefined): StatusRemediation | null {
  return remediation === 'refresh' || remediation === 'open_bot' ? remediation : null
}

export function statusTrust(dto: StatusDTO): StatusTrustItem[] {
  return [
    { key: 'wallet', label: TRUST_STEP.wallet, done: Boolean(dto.account_masked) },
    { key: 'agent', label: TRUST_STEP.agent, done: Boolean(dto.signer_masked) && dto.permissions_state === 'valid' },
    { key: 'builder', label: TRUST_STEP.builder, done: isBuilderVerified(dto) },
    { key: 'sync', label: TRUST_STEP.sync, done: dto.state === 'ready' },
  ]
}

export const TRANSPORT_STALE_WARNING = 'Связь с сервером потеряна. Показаны последние полученные данные.'
export const AGENT_EVIDENCE_EXPIRED_NOTE = 'Срок подтверждения истёк — проверяем заново.'
