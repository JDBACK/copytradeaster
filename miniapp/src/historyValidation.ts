import type { ActivityFeedPage, RiskPreviewDTO, TradeDetailDTO, TradeEventsPage, TradeListPage, TradeResponseDTO } from './types'

const rec = (v: unknown): v is Record<string, unknown> => v !== null && typeof v === 'object' && !Array.isArray(v)
const str = (v: unknown): v is string => typeof v === 'string'
const optStr = (v: unknown) => v === null || str(v)
const money = (v: unknown) => str(v) && /^-?\d+(\.\d+)?$/.test(v)
const optMoney = (v: unknown) => v === null || money(v)
const int = (v: unknown) => typeof v === 'number' && Number.isSafeInteger(v) && v >= 0
const list = (v: unknown, ok: (x: unknown) => boolean) => Array.isArray(v) && v.every(ok)

const component = (v: unknown) =>
  rec(v) && money(v.known_amount) && ['complete', 'partial', 'unavailable'].includes(String(v.state)) && list(v.issues, str)
const result = (v: unknown) =>
  v === null || (rec(v) && money(v.gross) && optMoney(v.net) && component(v.commission) && component(v.funding) && component(v.builder) && list(v.issues, str) && str(v.result_state) && optStr(v.as_of) && int(v.revision))
const trade = (v: unknown) =>
  rec(v) && str(v.trade_ref) && str(v.symbol) && optStr(v.quantity_asset) &&
  (v.side === null || v.side === 'LONG' || v.side === 'SHORT') &&
  ['open', 'closed'].includes(String(v.state)) && ['copy', 'external', 'mixed', 'unknown'].includes(String(v.source)) &&
  optStr(v.opened_at) && optStr(v.closed_at) && optMoney(v.executed_qty) &&
  money(v.realized_pnl_gross_usdt) && optMoney(v.net_pnl_usdt) &&
  ['complete', 'partial_history'].includes(String(v.quality)) && str(v.result_state) &&
  result(v.money) && optMoney(v.average_entry) && optMoney(v.average_exit)
const event = (v: unknown) =>
  rec(v) && str(v.event_ref) && str(v.text) && str(v.kind) && optStr(v.trade_ref) && str(v.occurred_at) &&
  rec(v.facts) && Object.values(v.facts).every(x => x === null || str(x) || typeof x === 'boolean' || (typeof x === 'number' && Number.isFinite(x)))
const fill = (v: unknown) =>
  rec(v) && ['trade_id', 'order_id', 'side', 'executed_at', 'role', 'position_side'].every(k => str(v[k])) &&
  ['quantity', 'price', 'realized_pnl', 'allocated_quantity', 'allocated_realized_pnl'].every(k => money(v[k]))

export const validTrades = (v: unknown): v is TradeListPage =>
  rec(v) && list(v.items, trade) && optStr(v.next_cursor) && optStr(v.as_of) && optStr(v.coverage_from) && typeof v.coverage_complete === 'boolean'
const validTradeDetail = (v: unknown): v is TradeDetailDTO =>
  rec(v) && trade(v.trade) && money(v.entry_qty) && money(v.exit_qty) && optMoney(v.remaining_qty) &&
  optMoney(v.average_entry) && optMoney(v.average_exit) && (v.duration_ms === null || int(v.duration_ms)) &&
  int(v.revision) && str(v.position_side) && str(v.result_state) && result(v.money)
export const validTradeEvents = (v: unknown): v is TradeEventsPage =>
  rec(v) && list(v.events, event) && list(v.fills, fill) &&
  ['next_cursor', 'fills_cursor', 'events_cursor', 'next_fills_cursor', 'next_events_cursor'].every(k => optStr(v[k]))
export const validFeed = (v: unknown): v is ActivityFeedPage =>
  rec(v) && list(v.items, event) && optStr(v.next_cursor) && int(v.high_water) && int(v.latest_seq) &&
  list(v.pending, x => rec(x) && optStr(x.symbol) && str(x.operation) && str(x.state) && int(x.age_seconds))
export const validRiskPreview = (v: unknown): v is RiskPreviewDTO =>
  rec(v) && optMoney(v.available_usdt) && optStr(v.snapshot_captured_at) &&
  ['fresh', 'stale', 'unavailable'].includes(String(v.freshness)) &&
  list(v.steps, x => rec(x) && money(x.risk_percent) && money(x.budget_usdt))
export const validTrade = (v: unknown): v is TradeResponseDTO =>
  validTradeDetail(v) || (rec(v) && v.kind === 'split' && str(v.ref) && list(v.targets, x => str(x) && /^[A-Za-z0-9_-]{1,128}$/.test(x)) && str(v.reason) && int(v.revision))
