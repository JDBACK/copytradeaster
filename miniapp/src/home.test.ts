import { describe, expect, it } from 'vitest'
import {
  homeViewModel, RESUME_CONFIRM_BODY, RESUME_CONFIRM_FLAT_BODY, resumeConfirmBody, snapshotLabel,
} from './home'
import type { ResumeContextDTO } from './types'
import { makeDashboard } from '../test/fixtures'

describe('home view model', () => {
  it.each([
    [{ copy_state: 'active' as const }, 'active', 'pause', 'Копирование включено', undefined],
    [{ copy_state: 'paused' as const }, 'paused', 'resume', undefined, 'Защита'],
    [{ copy_state: 'empty' as const }, 'empty', null, undefined, undefined],
    [{ copy_state: 'blocked' as const, message: 'Agent истёк' }, 'attention', null, undefined, 'Agent истёк'],
    [{ copy_state: 'degraded' as const }, 'attention', null, undefined, undefined],
  ])('maps %j to tone/action/copy', (overrides, tone, actionLabel, title, subPart) => {
    const view = homeViewModel(makeDashboard(overrides))
    expect(view.tone).toBe(tone)
    expect(view.actionLabel).toBe(actionLabel)
    if (title) expect(view.title).toBe(title)
    if (subPart) expect(view.subtitle).toContain(subPart)
  })

  it('picks resume confirmation copy from proven context and stays neutral when stale/unknown', () => {
    expect(resumeConfirmBody({ snapshot_freshness: 'fresh', master_in_position: false, permission_ok: true }))
      .toBe(RESUME_CONFIRM_FLAT_BODY)
    expect(resumeConfirmBody({ snapshot_freshness: 'fresh', master_in_position: true, permission_ok: true }))
      .toBe(RESUME_CONFIRM_BODY)

    const neutral: Array<ResumeContextDTO | null | undefined> = [
      undefined, null,
      { snapshot_freshness: 'fresh', master_in_position: null, permission_ok: null },
      { snapshot_freshness: 'stale', master_in_position: false, permission_ok: true },
      { snapshot_freshness: 'unavailable', master_in_position: true, permission_ok: true },
    ]
    for (const ctx of neutral) {
      const body = resumeConfirmBody(ctx)
      expect(body).not.toBe(RESUME_CONFIRM_FLAT_BODY)
      expect(body).not.toBe(RESUME_CONFIRM_BODY)
      expect(body).not.toContain('Мастер сейчас в позиции')
      expect(body).toContain('После проверки актуального состояния')
    }
  })

  it('never substitutes account updated_at for a missing exchange snapshot', () => {
    expect(snapshotLabel(undefined)).toBeNull()
    expect(snapshotLabel(null)).toBeNull()
    expect(snapshotLabel('2026-09-10T11:05:00Z')).toMatch(/\d{2}:\d{2}/)
  })
})
