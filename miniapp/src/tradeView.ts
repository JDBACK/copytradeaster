import { formatUsdt } from './format'
import type { FillFacts, MoneyComponent, PositionSummaryDTO } from './types'

export function formatMoneyComponentValue(
  key: 'commission' | 'funding' | 'builder',
  component: MoneyComponent,
): string {
  if (component.state === 'unavailable') return 'Не проверено'
  // Under included_in_commission policy, the Builder fee is charged inside the
  // exchange COMMISSION flow and reported as complete 0. Naming that directly
  // avoids printing a misleading "0,00 USDT" right under trading commissions.
  if (key === 'builder' && component.state === 'complete' && Number(component.known_amount) === 0) {
    return 'Включена в комиссию'
  }
  return `${formatUsdt(component.known_amount)}${component.state === 'partial' ? ' · частично' : ''}`
}
export function orderedPositions(positions: PositionSummaryDTO[], attention = false, search = '') {
  return positions.filter(p => (!attention || p.protection_state !== 'protected') && p.symbol.toUpperCase().includes(search.trim().toUpperCase())).sort((a, b) => Number(a.protection_state === 'protected') - Number(b.protection_state === 'protected') || a.symbol.localeCompare(b.symbol) || a.side.localeCompare(b.side))
}
export const MONEY_ISSUES: Record<string, string> = {
  partial_history: 'Начало истории восстановлено не полностью', income_incomplete: 'Начисления ещё не сверены', fill_missing: 'Не все исполнения доступны', shared_fill_commission: 'Комиссия общего исполнения уточняется', commission_missing: 'Комиссия не подтверждена', commission_mismatch: 'Комиссия требует сверки', non_usdt_cost: 'Есть начисление в другой валюте', funding_unattributed: 'Funding не распределён', builder_unknown: 'Комиссия Builder не подтверждена', builder_unattributed: 'Комиссия Builder не распределена', builder_policy_conflict: 'Требуется сверка комиссии Builder',
}
export const moneyIssue = (issue: string) => MONEY_ISSUES[issue] ?? 'Состав результата требует сверки'

/** Group only proven order identities; never aggregate prices or money in JS. */
export function groupTradeFills(fills: FillFacts[]) {
  const groups = new Map<string, FillFacts[]>()
  for (const fill of fills) {
    const key = `${fill.order_id}:${fill.role}`
    const group = groups.get(key) ?? []
    group.push(fill)
    groups.set(key, group)
  }
  return [...groups].map(([key, items]) => ({ key, items }))
}
