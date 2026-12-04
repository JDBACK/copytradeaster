import { describe, expect, it } from 'vitest'
import {
  asterRowValue, copyRowValue, formatAge, lastCheckRowValue, needsPermissionReproof,
  overallValue, permissionsRowValue, positionsRowValue, reasonCopy, remediationOf,
  statusTrust, systemRowValue, TRANSPORT_STALE_WARNING,
} from './systemStatus'
import { makeStatus } from '../test/fixtures'

describe('systemStatus view-model', () => {
  it.each([
    ['ready', 'Всё работает', 'success'],
    ['stale', 'Данные устарели', 'warning'],
    ['degraded', 'Требуется проверка', 'warning'],
    ['blocked', 'Требуется действие', 'danger'],
    [undefined, 'Неизвестно', 'muted'],
  ] as const)('overallValue(%s)', (state, label, tone) => {
    expect(overallValue(state)).toEqual({ label, tone })
  })

  it('maps diagnostic rows and ages without inventing facts', () => {
    expect(systemRowValue('ready')).toEqual({ label: 'Работает', tone: 'success' })
    expect(systemRowValue('stale')).toEqual({ label: 'Данные устарели', tone: 'warning' })
    expect(copyRowValue('active')).toEqual({ label: 'Включено', tone: 'success' })
    expect(copyRowValue('paused')).toEqual({ label: 'На паузе', tone: 'warning' })
    expect(asterRowValue('ok')).toEqual({ label: 'Подключён', tone: 'success' })
    expect(asterRowValue('unknown')).toEqual({ label: 'Неизвестно', tone: 'muted' })
    expect(permissionsRowValue('valid')).toEqual({ label: 'Подтверждены', tone: 'success' })
    expect(permissionsRowValue('stale')).toEqual({ label: 'Проверены ранее', tone: 'muted' })
    expect(permissionsRowValue('blocked')).toEqual({ label: 'Отклонены', tone: 'danger' })
    expect(positionsRowValue(2)).toEqual({ label: '2', tone: 'muted' })
    expect(positionsRowValue(null)).toEqual({ label: '—', tone: 'muted' })
    expect(positionsRowValue(undefined)).toEqual({ label: '—', tone: 'muted' })

    expect(lastCheckRowValue('2026-09-03T12:00:00+00:00', 45).label).toContain('45 сек назад')
    expect(lastCheckRowValue(null, null)).toEqual({ label: 'Не проверялось', tone: 'muted' })
    expect([formatAge(0), formatAge(45), formatAge(120), formatAge(null)]).toEqual([
      'только что', '45 сек назад', '2 мин назад', '—',
    ])
  })

  it('maps every typed reason and admits only the closed remediation set', () => {
    expect(reasonCopy('none')).toBeNull()
    const reasons = [
      'account_not_connected', 'account_disconnected', 'system_not_ready', 'system_stale',
      'system_degraded', 'aster_unavailable', 'snapshot_missing', 'snapshot_stale',
      'permission_unavailable', 'permission_stale', 'permission_invalid', 'copy_blocked', 'copy_degraded',
    ] as const
    for (const reason of reasons) expect(reasonCopy(reason)?.length).toBeGreaterThan(0)

    expect(remediationOf('refresh')).toBe('refresh')
    expect(remediationOf('open_bot')).toBe('open_bot')
    for (const invalid of [null, undefined, 'open_url', 'run_js', '']) {
      expect(remediationOf(invalid)).toBeNull()
    }
  })

  it('derives trust rail from evidence and keeps Builder neutral', () => {
    expect(statusTrust(makeStatus())).toEqual([
      { key: 'wallet', label: 'Кошелёк', done: true },
      { key: 'agent', label: 'Agent', done: true },
      { key: 'builder', label: 'Builder', done: false },
      { key: 'sync', label: 'Сверка', done: true },
    ])
    const stale = statusTrust(makeStatus({ state: 'stale', signer_masked: null }))
    expect(stale.filter((i) => ['builder', 'sync', 'agent'].includes(i.key)).every((i) => !i.done)).toBe(true)
    expect(TRANSPORT_STALE_WARNING).toContain('Связь с сервером потеряна')
    expect(TRANSPORT_STALE_WARNING).not.toMatch(/обнови/i)
  })

  it.each([
    [{ permissions_state: 'valid' as const, age_seconds: 12 }, false],
    [{ permissions_state: 'valid' as const, age_seconds: 61 }, true],
    [{ permissions_state: 'stale' as const, age_seconds: 5 }, true],
    [{ permissions_state: 'unavailable' as const }, true],
  ])('needsPermissionReproof(%j) -> %s', (input, expected) => {
    expect(needsPermissionReproof(input)).toBe(expected)
  })
})
