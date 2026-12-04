import { describe, expect, it } from 'vitest'
import { renderToStaticMarkup } from 'react-dom/server'
import { AUTH, noop } from '../test/fixtures'
import { MutationLockStore } from './mutationLocks'
import { failedCountTone } from './statusTones'
import { NotificationToggle, NotificationsScreen } from './screens/NotificationsScreen'

describe('MutationLockStore', () => {
  it('admits exactly one of two taps landing before a re-render', () => {
    const locks = new MutationLockStore()
    const first = locks.acquire('notifications', noop)
    expect(first).not.toBeNull()
    expect(locks.state('notifications')).toBe('active')
    expect(locks.isLocked('notifications')).toBe(true)
    expect(locks.acquire('notifications', noop)).toBeNull()
    expect(locks.acquire('notifications', noop)).toBeNull()
    first?.()
    expect(locks.state('notifications')).toBeNull()
    const next = locks.acquire('notifications', noop)
    expect(next).not.toBeNull()
    next?.()
  })

  it('keeps release idempotent so extra calls never unlock a newer mutation', () => {
    const locks = new MutationLockStore()
    const first = locks.acquire('notifications', noop)
    first?.()
    first?.()
    const second = locks.acquire('notifications', noop)
    expect(second).not.toBeNull()
    first?.()
    expect(locks.state('notifications')).toBe('active')
    expect(locks.acquire('notifications', noop)).toBeNull()
    second?.()
    expect(locks.state('notifications')).toBeNull()
  })

  it('transitions active -> unknown on ambiguous outcome and stays locked until resolved', () => {
    const changed: string[] = []
    const onChange = (k: string) => { changed.push(k) }
    const locks = new MutationLockStore()
    const release = locks.acquire('notifications', onChange)
    expect(locks.markUnknown('notifications', 'notifications', 7, onChange)).toBe(true)
    release?.()
    expect(locks.state('notifications')).toBe('unknown')
    expect(locks.unknownReason('notifications')).toBe('notifications')
    expect(locks.unknownSinceRevision('notifications')).toBe(7)
    expect(locks.acquire('notifications', onChange)).toBeNull()
    expect(locks.resolveUnknown('notifications', onChange)).toBe(true)
    expect(locks.state('notifications')).toBeNull()
    expect(locks.unknownReason('notifications')).toBeNull()
    expect(changed).toEqual(['notifications', 'notifications', 'notifications'])
  })
})

describe('failedCountTone', () => {
  it('paints only real failures', () => {
    expect(failedCountTone(0)).toBe('muted')
    expect(failedCountTone(3)).toBe('danger')
  })
})

describe('NotificationsScreen & NotificationToggle render', () => {
  it('renders the loading skeleton without a switch before data arrives', () => {
    const html = renderToStaticMarkup(<NotificationsScreen auth={AUTH} />)
    expect(html).toContain('Уведомления')
    expect(html).toContain('Загрузка настроек уведомлений')
    expect(html).not.toContain('role="switch"')
  })

  it('renders the loading state without a manual retry button', () => {
    expect(renderToStaticMarkup(<NotificationsScreen auth={AUTH} />)).not.toContain('Повторить')
  })

  it('is a role=switch button with aria-checked bound to the confirmed state', () => {
    const html = renderToStaticMarkup(<NotificationToggle enabled onToggle={noop} saving={false} />)
    expect(html).toContain('role="switch"')
    expect(html).toContain('aria-checked="true"')
    expect(html).toContain('aria-label="Уведомления о сделках"')
    expect(html).not.toContain('disabled')
  })

  it('renders aria-checked=false and blocks interaction while saving', () => {
    const html = renderToStaticMarkup(<NotificationToggle enabled={false} onToggle={noop} saving />)
    expect(html).toContain('aria-checked="false"')
    expect(html).toContain('disabled')
    expect(html).toContain('aria-busy="true"')
  })
})
