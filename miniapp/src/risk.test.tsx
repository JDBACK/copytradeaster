import { describe, expect, it } from 'vitest'
import { renderToStaticMarkup } from 'react-dom/server'
import { AUTH, makeRisk, noop } from '../test/fixtures'
import { NestedRoute } from './components/AppShell'
import { RiskRuler } from './components/RiskRuler'
import { RiskScreen } from './screens/RiskScreen'
import { enumerateRiskSteps, formatRiskPercent, isRiskAllowed, isRiskDirty, nearestRiskStep } from './riskView'

const FORBIDDEN = ['account_id', 'command_key', 'client_order_id', 'private_key', 'nonce', 'payload', 'max_leverage', 'max_entry_deviation']

describe('enumerateRiskSteps', () => {
  it('enumerates the exact current policy grid without float drift', () => {
    expect(enumerateRiskSteps(makeRisk())).toEqual(['0.005', '0.01', '0.015', '0.02', '0.025', '0.03', '0.035', '0.04', '0.045', '0.05'])
  })

  it('derives everything from the DTO, never from a hardcoded policy', () => {
    expect(enumerateRiskSteps(makeRisk({ min: '0.02', max: '0.04', step: '0.01', presets: ['0.02', '0.03', '0.04'] }))).toEqual(['0.02', '0.03', '0.04'])
  })

  it('refuses degenerate policies instead of inventing positions', () => {
    expect(enumerateRiskSteps(makeRisk({ step: '0' }))).toEqual([])
    expect(enumerateRiskSteps(makeRisk({ min: '0.05', max: '0.01' }))).toEqual([])
    expect(enumerateRiskSteps(makeRisk({ max: '0.047' }))).toEqual([])
    expect(enumerateRiskSteps(makeRisk({ min: 'abc' }))).toEqual([])
    expect(enumerateRiskSteps(makeRisk({ min: '0', max: '100', step: '0.005' }))).toEqual([])
  })

  it('every enumerated position passes the local policy gate', () => {
    const policy = makeRisk()
    for (const step of enumerateRiskSteps(policy)) expect(isRiskAllowed(policy, step)).toBe(true)
  })
})

describe('nearestRiskStep & formatRiskPercent & isRiskAllowed & isRiskDirty', () => {
  it('rounds to the nearest grid step without float drift', () => {
    const policy = makeRisk()
    expect(nearestRiskStep(policy, '0.012')).toBe('0.01')
    expect(nearestRiskStep(policy, '0.013')).toBe('0.015')
    expect(nearestRiskStep(policy, '0.0125')).toBe('0.015')
    expect(nearestRiskStep(policy, '0.03')).toBe('0.03')
  })

  it('clamps out-of-range values to the grid edges', () => {
    const policy = makeRisk()
    expect(nearestRiskStep(policy, '0.001')).toBe('0.005')
    expect(nearestRiskStep(policy, '0.09')).toBe('0.05')
  })

  it('returns null on degenerate policy or garbage input', () => {
    expect(nearestRiskStep(makeRisk({ step: '0' }), '0.012')).toBeNull()
    expect(nearestRiskStep(makeRisk(), 'abc')).toBeNull()
  })

  it('renders server fractions as Russian percents', () => {
    expect(formatRiskPercent('0.01')).toBe('1,0%')
    expect(formatRiskPercent('0.02')).toBe('2,0%')
    expect(formatRiskPercent('0.015')).toBe('1,5%')
    expect(formatRiskPercent(null)).toBe('—')
    expect(formatRiskPercent('garbage')).toBe('—')
  })

  it('accepts the grid edges and mid-grid steps', () => {
    const policy = makeRisk()
    for (const fraction of ['0.005', '0.01', '0.015', '0.03', '0.05']) expect(isRiskAllowed(policy, fraction)).toBe(true)
  })

  it('rejects out-of-range and off-step fractions', () => {
    const policy = makeRisk()
    for (const fraction of ['0.004', '0.001', '0.055', '0.06', '0.012', '0.007', '0.011', 'abc']) expect(isRiskAllowed(policy, fraction)).toBe(false)
  })

  it('derives isRiskAllowed from the DTO, never from a hardcoded policy', () => {
    const narrow = makeRisk({ min: '0.02', max: '0.04', step: '0.01', presets: ['0.02', '0.03', '0.04'] })
    expect(isRiskAllowed(narrow, '0.01')).toBe(false)
    expect(isRiskAllowed(narrow, '0.03')).toBe(true)
    expect(isRiskAllowed(narrow, '0.05')).toBe(false)
  })

  it('is clean only when confirmed and selected match', () => {
    expect(isRiskDirty('0.01', '0.01')).toBe(false)
    expect(isRiskDirty('0.01', '0.02')).toBe(true)
    expect(isRiskDirty('0.01', '0.015')).toBe(true)
  })
})

describe('RiskRuler & RiskScreen render', () => {
  const steps = enumerateRiskSteps(makeRisk())

  it('renders one tick per grid position from props, never hardcoded', () => {
    const html = renderToStaticMarkup(<RiskRuler steps={steps} active="0.01" onPick={noop} />)
    expect(steps).toHaveLength(10)
    for (const label of ['0,5%', '1,0%', '1,5%', '2,0%', '2,5%', '3,0%', '3,5%', '4,0%', '4,5%', '5,0%']) expect(html).toContain(label)
    expect(html).not.toContain('<input')
  })

  it('marks exactly the active tick as selected', () => {
    const html = renderToStaticMarkup(<RiskRuler steps={steps} active="0.02" onPick={noop} />)
    expect(html).toContain('radiogroup')
    expect(html.match(/aria-checked="true"/g) ?? []).toHaveLength(1)
    expect(html).toContain('risk-tick-btn num active')
    expect(html.match(/<button[^>]*aria-checked="true"[^>]*>.*?<\/button>/)?.[0] ?? '').toContain('2,0%')
  })

  it('exposes every position as a labelled radio for tap/keyboard handlers', () => {
    const html = renderToStaticMarkup(<RiskRuler steps={steps} active="0.01" onPick={noop} />)
    expect(html.match(/data-fraction="0\.0\d5?"/g)).toHaveLength(10)
    expect(html.match(/role="radio"/g)).toHaveLength(10)
  })

  it('leaks no internal identifiers into the ruler markup', () => {
    const html = renderToStaticMarkup(<RiskRuler steps={steps} active="0.01" onPick={noop} />).toLowerCase()
    for (const key of FORBIDDEN) expect(html).not.toContain(key)
  })

  it('renders the loading frame with the heading and no strip before data arrives', () => {
    const html = renderToStaticMarkup(<RiskScreen auth={AUTH} />)
    expect(html).toContain('Риск на Stop')
    expect(html).toContain('Загрузка настроек риска')
    expect(html).not.toContain('risk-ruler')
    expect(html).not.toContain('risk-toast')
    expect(html).not.toContain('Сохранить')
  })

  it('leaks no internal identifiers into the loading markup', () => {
    const html = renderToStaticMarkup(<RiskScreen auth={AUTH} />).toLowerCase()
    for (const key of FORBIDDEN) expect(html).not.toContain(key)
  })

  it("renders RiskScreen for { kind: 'risk' }", () => {
    expect(renderToStaticMarkup(<NestedRoute nested={{ kind: 'risk' }} auth={AUTH} />)).toContain('Риск на Stop')
  })
})
