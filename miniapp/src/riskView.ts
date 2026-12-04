import type { RiskDTO } from './types'

const MAX_STRIP_STEPS = 200

function scaledToFraction(scaled: number): string {
  const head = Math.floor(scaled / 100_000)
  const trimmed = String(scaled % 100_000).padStart(5, '0').replace(/0+$/, '')
  return trimmed ? `${head}.${trimmed}` : `${head}`
}

function fractionToScaled(raw: string): number | null {
  const text = raw.trim()
  if (!/^\d+(\.\d+)?$/.test(text)) return null
  const [head, tail = ''] = text.split('.')
  if (tail.length > 5 && !/^0+$/.test(tail.slice(5))) return null
  const scaled = Number(head) * 100_000 + Number(tail.slice(0, 5).padEnd(5, '0'))
  return Number.isSafeInteger(scaled) ? scaled : null
}

function parseGrid(dto: RiskDTO): { min: number; max: number; step: number } | null {
  const min = fractionToScaled(dto.min)
  const max = fractionToScaled(dto.max)
  const step = fractionToScaled(dto.step)
  if (min === null || max === null || step === null || step <= 0 || max < min) return null
  return { min, max, step }
}

export function enumerateRiskSteps(dto: RiskDTO): string[] {
  const grid = parseGrid(dto)
  if (!grid || (grid.max - grid.min) % grid.step !== 0) return []
  const count = (grid.max - grid.min) / grid.step
  if (count > MAX_STRIP_STEPS) return []
  return Array.from({ length: count + 1 }, (_, i) => scaledToFraction(grid.min + i * grid.step))
}

export function nearestRiskStep(dto: RiskDTO, fraction: string): string | null {
  const value = fractionToScaled(fraction)
  const grid = parseGrid(dto)
  if (value === null || !grid || (grid.max - grid.min) % grid.step !== 0) return null
  const clamped = Math.min(grid.max, Math.max(grid.min, value))
  return scaledToFraction(grid.min + Math.round((clamped - grid.min) / grid.step) * grid.step)
}

export function formatRiskPercent(fraction: string | null | undefined): string {
  if (fraction === null || fraction === undefined) return '—'
  const rate = Number(fraction)
  if (!Number.isFinite(rate)) return '—'
  return `${(rate * 100).toLocaleString('ru-RU', { minimumFractionDigits: 1, maximumFractionDigits: 1 })}%`
}

export function isRiskAllowed(dto: RiskDTO, fraction: string): boolean {
  const value = fractionToScaled(fraction)
  const grid = parseGrid(dto)
  if (value === null || !grid || value < grid.min || value > grid.max) return false
  return (value - grid.min) % grid.step === 0
}

export function isRiskDirty(confirmed: string, selected: string): boolean {
  const a = fractionToScaled(confirmed)
  const b = fractionToScaled(selected)
  return a === null || b === null ? confirmed !== selected : a !== b
}
