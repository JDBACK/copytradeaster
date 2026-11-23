/** Tests for the Notifications screen (P2.3) and shared MutationLockStore
 * double-tap / unknown-outcome lock semantics. */

import { describe, expect, it } from 'vitest'
import { renderToStaticMarkup } from 'react-dom/server'
import { MutationLockStore } from './mutationLocks'
import { failedCountTone } from './notificationsView'
import { NotificationToggle, NotificationsScreen } from './screens/NotificationsScreen'

describe('MutationLockStore (synchronous double-tap and unknown-outcome lock)', () => {
  it('admits exactly one of two taps landing before a re-render', () => {
    const locks = new MutationLockStore()
    const noop = () => {}
    const first = locks.acquire('notifications', noop)
    expect(first).not.toBeNull()
    expect(locks.state('notifications')).toBe('active')
    expect(locks.isLocked('notifications')).toBe(true)
    // Second and third clicks in the same tick are rejected while active.
    expect(locks.acquire('notifications', noop)).toBeNull()
    expect(locks.acquire('notifications', noop)).toBeNull()
    // Reopening happens only when the in-flight mutation releases.
    first?.()
    expect(locks.state('notifications')).toBeNull()
    const next = locks.acquire('notifications', noop)
    expect(next).not.toBeNull()
    next?.()
  })

  it('keeps release idempotent so extra calls never unlock a newer mutation', () => {
    const locks = new MutationLockStore()
    const noop = () => {}
    const first = locks.acquire('notifications', noop)
    expect(first).not.toBeNull()
    first?.()
    first?.()
    const second = locks.acquire('notifications', noop)
    expect(second).not.toBeNull()
    // Calling the stale release handle must not clear the second lock.
    first?.()
    expect(locks.state('notifications')).toBe('active')
    expect(locks.acquire('notifications', noop)).toBeNull()
    second?.()
    expect(locks.state('notifications')).toBeNull()
  })

  it('transitions active -> unknown on ambiguous outcome and stays locked until resolved', () => {
    const changed: string[] = []
    const onChange = (resourceKey: string) => {
      changed.push(resourceKey)
    }
    const locks = new MutationLockStore()
    const release = locks.acquire('notifications', onChange)
    expect(release).not.toBeNull()
    expect(locks.markUnknown('notifications', 'notifications', 7, onChange)).toBe(true)
    release?.()
    // Releasing the active flight preserves the unknown lock until strong read confirms.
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

describe('NotificationsScreen render', () => {
  it('renders the loading skeleton without a switch before data arrives', () => {
    const html = renderToStaticMarkup(
      <NotificationsScreen auth={{ initData: 'test' }} />,
    )
    expect(html).toContain('Уведомления')
    expect(html).toContain('Загрузка настроек уведомлений')
    expect(html).not.toContain('role="switch"')
  })

  it('renders the loading state without a manual retry button', () => {
    const html = renderToStaticMarkup(
      <NotificationsScreen auth={{ initData: 'test' }} />,
    )
    expect(html).not.toContain('Повторить')
  })
})

describe('NotificationToggle accessibility', () => {
  it('is a role=switch button with aria-checked bound to the confirmed state', () => {
    const html = renderToStaticMarkup(
      <NotificationToggle enabled onToggle={() => {}} saving={false} />,
    )
    expect(html).toContain('role="switch"')
    expect(html).toContain('aria-checked="true"')
    expect(html).toContain('aria-label="Уведомления о сделках"')
    expect(html).not.toContain('disabled')
  })

  it('renders aria-checked=false and blocks interaction while saving', () => {
    const html = renderToStaticMarkup(
      <NotificationToggle enabled={false} onToggle={() => {}} saving />,
    )
    expect(html).toContain('aria-checked="false"')
    expect(html).toContain('disabled')
    expect(html).toContain('aria-busy="true"')
  })
})
