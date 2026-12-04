import type { LabeledTone, StatusTone } from './statusTones'
import type { AccountBuilderDTO, AccountBuilderReason, AccountBuilderState } from './types'

export type AccountBuilderTone = StatusTone

export const isBuilderVerified = (dto: { builder_verified?: boolean }): boolean => dto.builder_verified === true
export const isAccountBuilderVerified = (dto: AccountBuilderDTO): boolean => dto.state === 'verified'

const STATE_COPY_MAP: Record<AccountBuilderState, LabeledTone> = {
  verified: { label: 'Builder подтверждён', tone: 'success' },
  expiring: { label: 'Требуется переавторизация', tone: 'warning' },
  stale: { label: 'Данные устарели', tone: 'warning' },
  blocked: { label: 'Требуется переавторизация', tone: 'danger' },
  unavailable: { label: 'Проверка недоступна', tone: 'muted' },
  not_applicable: { label: 'Прямое подключение', tone: 'muted' },
}

const REASON_COPY_MAP: Record<AccountBuilderReason, string> = {
  none: 'Agent и Builder подтверждены подписями Aster.',
  direct_account: 'Аккаунт подключён напрямую, без Builder. Это нормальное состояние.',
  account_disconnected: 'Локальные данные отключены. Подключите аккаунт заново.',
  agent_invalid: 'Agent отклонён проверкой Aster. Требуется переавторизация.',
  agent_expiring: 'Срок Agent подходит к концу. Обновите авторизацию заранее.',
  builder_not_confirmed: 'Aster не подтвердил Builder для этого аккаунта.',
  builder_mismatch: 'На Aster зарегистрирован другой Builder. Локальное подтверждение сброшено.',
  fee_mismatch: 'Комиссия на Aster отличается от ожидаемой. Локальное подтверждение сброшено.',
  transient_unavailable: 'Aster временно недоступен. Показаны последние подтверждённые данные.',
  snapshot_missing: 'Подтверждённых данных пока нет. Запустите перепроверку.',
  identity_changed: 'Аккаунт изменился во время проверки. Повторите действие.',
}

export const stateCopy = (state: AccountBuilderState): LabeledTone =>
  STATE_COPY_MAP[state] ?? { label: 'Неизвестно', tone: 'muted' }

export const reasonCopy = (reason: AccountBuilderReason): string =>
  REASON_COPY_MAP[reason] ?? 'Состояние неизвестно. Запустите перепроверку.'

export const DISCONNECT_CONFIRM_TITLE = 'Отключить аккаунт?'
export const DISCONNECT_CONFIRM_BODY =
  'Сервис сначала поставит аккаунт на паузу. Отключение разрешено только без открытых ' +
  'позиций, ордеров и выполняющихся команд. Локальные данные и привязка будут удалены. ' +
  'Авторизация Agent и Builder на стороне Aster этим действием не отзывается.'
