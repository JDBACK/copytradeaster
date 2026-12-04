import { validFeed, validRiskPreview, validTrade, validTradeEvents, validTrades } from './historyValidation'
import {
  ACCESS_STATES, ACCOUNT_BUILDER_REASONS, ACCOUNT_BUILDER_STATES, ACTIVITY_CATEGORIES,
  ACTIVITY_FILTERS, ACTIVITY_STATUSES, ASTER_STATES, CONNECTION_STATES, COPY_STATES,
  ONBOARDING_STATES, PERMISSIONS_STATES, POSITION_SIDES, PROTECTION_STATES, STATUS_REASONS,
  STATUS_STATES, SYSTEM_STATES,
  type AccountBuilderDTO, type ActivityFilter, type ActivityPageDTO, type BuilderOnboardedDTO,
  type BuilderPrepareDTO, type BuilderReauthorizedDTO, type ConfirmationDTO, type DashboardDTO,
  type MiniAppSessionDTO, type NotificationSettingsDTO, type PositionPageDTO, type RiskDTO,
  type StatusDTO, type TradePeriod,
} from './types'

export class ApiError extends Error {
  readonly status: number
  readonly code: string
  constructor(status: number, code: string, message: string) {
    super(message)
    this.status = status
    this.code = code
  }
}

export interface AuthContext { initData: string; devUserId?: number }
export interface LiveTicketDTO { ticket: string; expires_in: number }
export type RequestOptions = { timeoutMs?: number; signal?: AbortSignal }
type Validator<T> = (value: unknown) => value is T

export const isRecord = (v: unknown): v is Record<string, unknown> => v !== null && typeof v === 'object' && !Array.isArray(v)
export const hasStr = (v: Record<string, unknown>, k: string): boolean => typeof v[k] === 'string'
export const hasNum = (v: Record<string, unknown>, k: string): boolean => typeof v[k] === 'number' && Number.isFinite(v[k])
export const hasBool = (v: Record<string, unknown>, k: string): boolean => typeof v[k] === 'boolean'
export const oneOf = (v: unknown, allowed: readonly string[]): boolean => typeof v === 'string' && allowed.includes(v)
export const isNumLike = (v: unknown): boolean => typeof v === 'string' || (typeof v === 'number' && Number.isFinite(v))
export const isAuthError = (err: unknown): boolean => err instanceof ApiError && (err.status === 401 || err.code === 'invalid_session')
export const errorCodeOf = (err: unknown, fallback = 'network_error'): string =>
  err instanceof ApiError ? err.code : err && typeof err === 'object' && 'code' in err && typeof err.code === 'string' ? err.code : fallback

const rec = <T>(check: (v: Record<string, unknown>) => boolean): Validator<T> => (v: unknown): v is T => isRecord(v) && check(v)
const validPosition = rec<unknown>((v) =>
  hasStr(v, 'symbol') && oneOf(v.side, POSITION_SIDES) && isNumLike(v.qty) && isNumLike(v.entry_price) &&
  isNumLike(v.mark_price) && isNumLike(v.unrealized_profit) && hasNum(v, 'leverage') && oneOf(v.protection_state, PROTECTION_STATES))
const validActivityItem = rec<unknown>((v) =>
  oneOf(v.category, ACTIVITY_CATEGORIES) && hasStr(v, 'title') && oneOf(v.status, ACTIVITY_STATUSES))
const hasBuilderReceipt = (v: Record<string, unknown>): boolean =>
  ['account_id', 'account_masked', 'signer_masked', 'builder_name', 'max_fee_rate'].every((k) => hasStr(v, k)) &&
  hasNum(v, 'agent_expires_at_ms') && hasBool(v, 'paused')

const validators = {
  liveTicket: rec<LiveTicketDTO>((v) => hasStr(v, 'ticket') && hasNum(v, 'expires_in')),
  session: rec<MiniAppSessionDTO>((v) =>
    hasNum(v, 'user_id') && oneOf(v.access_state, ACCESS_STATES) && hasStr(v, 'environment') && hasBool(v, 'account_connected') &&
    (v.connection_state === undefined || oneOf(v.connection_state, CONNECTION_STATES)) &&
    (v.copy_state === undefined || oneOf(v.copy_state, COPY_STATES)) &&
    (v.onboarding_state === undefined || v.onboarding_state === null || oneOf(v.onboarding_state, ONBOARDING_STATES))),
  dashboard: rec<DashboardDTO>((v) =>
    oneOf(v.copy_state, COPY_STATES) && oneOf(v.system_state, SYSTEM_STATES) && hasBool(v, 'notification_enabled') && hasBool(v, 'is_admin')),
  positions: rec<PositionPageDTO>((v) =>
    Array.isArray(v.positions) && v.positions.every(validPosition) && hasNum(v, 'count') && oneOf(v.system_state, SYSTEM_STATES) && hasBool(v, 'is_stale')),
  activity: rec<ActivityPageDTO>((v) =>
    Array.isArray(v.items) && v.items.every(validActivityItem) && hasNum(v, 'page') &&
    hasBool(v, 'has_previous') && hasBool(v, 'has_next') && oneOf(v.filter, ACTIVITY_FILTERS)),
  notifications: rec<NotificationSettingsDTO>((v) => hasBool(v, 'enabled') && hasNum(v, 'pending') && hasNum(v, 'failed')),
  risk: rec<RiskDTO>((v) =>
    ['risk_percent', 'min', 'max', 'step', 'risk_base'].every((k) => hasStr(v, k)) &&
    Array.isArray(v.presets) && v.presets.every((item) => typeof item === 'string')),
  status: rec<StatusDTO>((v) =>
    oneOf(v.state, STATUS_STATES) && oneOf(v.system_state, SYSTEM_STATES) && oneOf(v.copy_state, COPY_STATES) &&
    oneOf(v.aster_state, ASTER_STATES) && oneOf(v.permissions_state, PERMISSIONS_STATES) && isRecord(v.permissions) && oneOf(v.reason, STATUS_REASONS)),
  confirmation: rec<ConfirmationDTO>((v) => hasStr(v, 'token') && hasStr(v, 'action')),
  builderPrepare: rec<BuilderPrepareDTO>((v) => 'pending_id' in v && (v.pending_id === null || typeof v.pending_id === 'string')),
  builderOnboarded: rec<BuilderOnboardedDTO>((v) =>
    hasBuilderReceipt(v) && hasStr(v, 'position_mode') && (typeof v.available_usdt === 'string' || typeof v.available_usdt === 'number')),
  accountBuilder: rec<AccountBuilderDTO>((v) =>
    oneOf(v.identity_source, ['direct', 'builder']) && oneOf(v.state, ACCOUNT_BUILDER_STATES) && oneOf(v.reason, ACCOUNT_BUILDER_REASONS) && isRecord(v.permission)),
  builderReauthorized: rec<BuilderReauthorizedDTO>(hasBuilderReceipt),
  ok: rec<{ ok: boolean }>((v) => hasBool(v, 'ok')),
}

const DEFAULT_TIMEOUT_MS = 15_000
const abortedError = () => Object.assign(new Error('aborted'), { name: 'AbortError' })

// Race response.json() explicitly against abort so WebViews ignoring fetch abort honor deadlines.
async function readJson(response: Response, signal: AbortSignal): Promise<unknown> {
  if (signal.aborted) throw abortedError()
  return await new Promise<unknown>((resolve, reject) => {
    const onAbort = () => reject(abortedError())
    signal.addEventListener('abort', onAbort, { once: true })
    void response.json().then(resolve, reject).finally(() => signal.removeEventListener('abort', onAbort))
  })
}

export async function post<T>(
  path: string,
  body: unknown,
  auth: AuthContext,
  options?: RequestOptions,
  validate?: Validator<T>,
): Promise<T> {
  const controller = new AbortController()
  let abortKind: 'timeout' | 'external' | null = null
  const timeoutId = setTimeout(() => {
    if (!controller.signal.aborted && abortKind === null) { abortKind = 'timeout'; controller.abort('timeout') }
  }, options?.timeoutMs ?? DEFAULT_TIMEOUT_MS)

  const external = options?.signal
  const onExternal = () => {
    if (!controller.signal.aborted) { abortKind = 'external'; controller.abort('aborted') }
  }
  if (external) {
    if (external.aborted) { clearTimeout(timeoutId); throw new ApiError(0, 'aborted', 'Запрос отменён.') }
    external.addEventListener('abort', onExternal, { once: true })
  }

  const headers: Record<string, string> = { 'Content-Type': 'application/json' }
  if (auth.initData) headers['X-Telegram-Init-Data'] = auth.initData
  if (auth.devUserId) headers['X-Dev-User-Id'] = String(auth.devUserId)

  try {
    const response = await fetch(path, { method: 'POST', headers, body: JSON.stringify(body ?? {}), signal: controller.signal })
    let data: unknown = null
    let validJson = true
    try { data = await readJson(response, controller.signal) }
    catch (error) { if (controller.signal.aborted) throw error; validJson = false }
    if (!response.ok) {
      const record = (validJson ? (data ?? {}) : {}) as { error?: string; message?: string }
      throw new ApiError(response.status, record.error ?? 'unclassified_error', record.message ?? 'Сервер вернул ошибку без описания.')
    }
    if (!validJson || !isRecord(data) || Object.keys(data).length === 0 || !(validate?.(data) ?? true)) {
      throw new ApiError(response.status, 'invalid_response', 'Сервер вернул некорректный ответ.')
    }
    return data as T
  } catch (error) {
    if (error instanceof ApiError) throw error
    if (controller.signal.aborted) {
      throw abortKind === 'external'
        ? new ApiError(0, 'aborted', 'Запрос отменён.')
        : new ApiError(0, 'timeout_error', 'Время ожидания ответа сервера истекло. Попробуйте снова.')
    }
    throw new ApiError(0, 'network_error', 'Нет связи с сервером. Проверьте интернет.')
  } finally {
    clearTimeout(timeoutId)
    external?.removeEventListener('abort', onExternal)
  }
}

const endpoint = <T>(path: string, validate: Validator<T>) =>
  (auth: AuthContext, body: unknown = {}, opt?: RequestOptions) => post(path, body, auth, opt, validate)

export const api = {
  session: (auth: AuthContext, opt?: RequestOptions) => endpoint('/miniapp/api/session', validators.session)(auth, {}, opt),
  liveTicket: (auth: AuthContext, opt?: RequestOptions) => endpoint('/miniapp/api/live-ticket', validators.liveTicket)(auth, {}, opt),
  dashboard: (auth: AuthContext, refresh = false, opt?: RequestOptions) => endpoint('/miniapp/api/dashboard', validators.dashboard)(auth, { refresh }, opt),
  positions: (auth: AuthContext, refresh = false, opt?: RequestOptions) => endpoint('/miniapp/api/positions', validators.positions)(auth, { refresh }, opt),
  activity: (auth: AuthContext, filter: ActivityFilter = 'all', page = 0, opt?: RequestOptions) => endpoint('/miniapp/api/activity', validators.activity)(auth, { filter, page }, opt),
  trades: (auth: AuthContext, query: { period?: TradePeriod; cursor?: string | null; limit?: number; symbol?: string } = {}, opt?: RequestOptions) => endpoint('/miniapp/api/trades', validTrades)(auth, query, opt),
  trade: (auth: AuthContext, tradeRef: string, opt?: RequestOptions) => endpoint('/miniapp/api/trade', validTrade)(auth, { trade_ref: tradeRef }, opt),
  tradeEvents: (auth: AuthContext, tradeRef: string, query: { fills_cursor?: string | null; events_cursor?: string | null; fills_limit?: number; events_limit?: number } = {}, opt?: RequestOptions) =>
    endpoint('/miniapp/api/trade/events', validTradeEvents)(auth, { trade_ref: tradeRef, ...query }, opt),
  activityFeed: (auth: AuthContext, filter: ActivityFilter = 'all', cursor: string | null = null, opt?: RequestOptions) =>
    endpoint('/miniapp/api/activity/feed', validFeed)(auth, { filter, cursor, limit: 20 }, opt),
  riskPreview: (auth: AuthContext, opt?: RequestOptions) => endpoint('/miniapp/api/risk/preview', validRiskPreview)(auth, {}, opt),
  notifications: (auth: AuthContext, opt?: RequestOptions) => endpoint('/miniapp/api/notifications', validators.notifications)(auth, {}, opt),
  setNotifications: (auth: AuthContext, enabled: boolean, opt?: RequestOptions) => endpoint('/miniapp/api/notifications/enabled', validators.notifications)(auth, { enabled }, opt),
  risk: (auth: AuthContext, opt?: RequestOptions) => endpoint('/miniapp/api/risk', validators.risk)(auth, {}, opt),
  status: (auth: AuthContext, refresh = false, opt?: RequestOptions) => endpoint('/miniapp/api/status', validators.status)(auth, { refresh }, opt),
  setRiskPercent: (auth: AuthContext, riskPercent: string, opt?: RequestOptions) => endpoint('/miniapp/api/risk/percent', validators.risk)(auth, { risk_percent: riskPercent }, opt),
  pause: (auth: AuthContext) => endpoint('/miniapp/api/pause', validators.dashboard)(auth),
  resume: (auth: AuthContext, confirmation?: ConfirmationDTO) => endpoint('/miniapp/api/resume', validators.dashboard)(auth, { confirmation }),
  beginConfirmation: (auth: AuthContext, action: string) => endpoint('/miniapp/api/confirmation/begin', validators.confirmation)(auth, { action }),
  confirmConfirmation: (auth: AuthContext, confirmation: ConfirmationDTO) => endpoint('/miniapp/api/confirmation/confirm', validators.dashboard)(auth, { confirmation }),
  builderPrepare: (auth: AuthContext, userAddress: string) => endpoint('/miniapp/api/builder/prepare', validators.builderPrepare)(auth, { user_address: userAddress }),
  builderSubmit: (auth: AuthContext, pendingId: string, signature: string, opt?: RequestOptions) => endpoint('/miniapp/api/builder/submit', validators.builderOnboarded)(auth, { pending_id: pendingId, signature }, opt),
  builderResumeAttempt: (auth: AuthContext, opt?: RequestOptions) => endpoint('/miniapp/api/builder/resume-attempt', validators.builderOnboarded)(auth, {}, opt),
  builderRecover: (auth: AuthContext, opt?: RequestOptions) => endpoint('/miniapp/api/builder/recover', validators.session)(auth, {}, opt),
  accountBuilder: (auth: AuthContext, refresh = false, opt?: RequestOptions) => endpoint('/miniapp/api/account-builder', validators.accountBuilder)(auth, { refresh }, opt),
  reauthorizePrepare: (auth: AuthContext) => endpoint('/miniapp/api/builder/reauthorize-prepare', validators.builderPrepare)(auth),
  reauthorizeSubmit: (auth: AuthContext, pendingId: string, signature: string) => endpoint('/miniapp/api/builder/reauthorize-submit', validators.builderReauthorized)(auth, { pending_id: pendingId, signature }),
  clientLog: (auth: AuthContext, payload: { level: string; event: string; code?: string | null; detail?: string | null }) =>
    endpoint('/miniapp/api/client-log', validators.ok)(auth, payload).catch(() => ({ ok: false })),
}
