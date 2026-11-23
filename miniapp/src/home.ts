/** Pure Home view-model (over DashboardDTO). */

import type { CopyState, DashboardDTO, ResumeContextDTO } from './types'
import { formatTime } from './format'

export type HomeTone = 'active' | 'paused' | 'empty' | 'attention'

export interface HomeViewModel {
  title: string
  subtitle: string
  tone: HomeTone
  /** Primary action label; null when the action lives in the bot. */
  actionLabel: 'pause' | 'resume' | null
}

const STATIC_HOME_STATES: Record<Exclude<CopyState, 'blocked'>, HomeViewModel> = {
  active: {
    title: 'Копирование включено',
    subtitle: 'Копирование включено',
    tone: 'active',
    actionLabel: 'pause',
  },
  paused: {
    title: 'Новые входы на паузе',
    subtitle: 'Защита и закрытия продолжают работать',
    tone: 'paused',
    actionLabel: 'resume',
  },
  empty: {
    title: 'Аккаунт не подключён',
    subtitle: 'Подключите Aster, чтобы начать копирование',
    tone: 'empty',
    actionLabel: null,
  },
  degraded: {
    title: 'Требуется проверка',
    subtitle: 'Обнаружены расхождения — проверка уже идёт',
    tone: 'attention',
    actionLabel: null,
  },
}

const UNKNOWN_HOME_STATE: HomeViewModel = {
  title: 'Состояние неизвестно',
  subtitle: 'Проверяем состояние — данные появятся сами',
  tone: 'attention',
  actionLabel: null,
}

export function homeViewModel(dashboard: DashboardDTO): HomeViewModel {
  if (dashboard.copy_state === 'blocked') {
    return {
      title: 'Копирование остановлено',
      subtitle: dashboard.message ?? 'Требуется действие — подробности в боте',
      tone: 'attention',
      actionLabel: null,
    }
  }
  return STATIC_HOME_STATES[dashboard.copy_state] ?? UNKNOWN_HOME_STATE
}

/** Timestamp of the last exchange snapshot, or null while there is none yet. */
export function snapshotLabel(capturedAt: string | null | undefined): string | null {
  return capturedAt ? formatTime(capturedAt) : null
}

/** Resume confirmation copy, without inaccurate safety claims. */
export const RESUME_CONFIRM_TITLE = 'Возобновить копирование?'
export const RESUME_CONFIRM_BODY =
  'Мастер сейчас в позиции. При возобновлении система может открыть позицию по текущей рыночной цене ' +
  'с расчётом риска и выставлением защиты.'
export const RESUME_CONFIRM_FLAT_BODY =
  'Новые входы снова станут доступны с текущими настройками риска. ' +
  'Закрытия и защитные действия продолжают работать.'

export function resumeConfirmBody(context?: ResumeContextDTO | null): string {
  if (context?.snapshot_freshness === 'fresh') {
    if (context.master_in_position === false) return RESUME_CONFIRM_FLAT_BODY
    if (context.master_in_position === true) return RESUME_CONFIRM_BODY
  }
  return 'После проверки актуального состояния система может открыть текущие позиции мастера по рыночной цене с расчётом риска и защитой. Новые входы снова станут доступны.'
}
