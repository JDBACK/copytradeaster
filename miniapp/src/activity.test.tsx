import { afterEach, describe, expect, it } from 'vitest'
import { renderToStaticMarkup } from 'react-dom/server'
import { AUTH } from '../test/fixtures'
import { ActivityScreen } from './screens/ActivityScreen'
import { dayBucket, type ActivityDayBucket } from './activityView'
import { formatTime } from './format'

describe('dayBucket', () => {
  it('classifies today, yesterday and earlier', () => {
    const now = new Date(2026, 8, 2, 13)
    expect(dayBucket(new Date(2026, 8, 2, 9).toISOString(), now)).toBe('today')
    expect(dayBucket(new Date(2026, 8, 1, 22).toISOString(), now)).toBe('yesterday')
    expect(dayBucket(new Date(2026, 7, 29, 10).toISOString(), now)).toBe('earlier')
    expect(dayBucket(null, now)).toBe('earlier')
    expect(dayBucket('not-a-date', now)).toBe('earlier')
  })
})

describe('ActivityScreen render (read-only UI contract)', () => {
  it('renders the title, brand and loading state in the initial render', () => {
    const html = renderToStaticMarkup(<ActivityScreen auth={AUTH} />)
    expect(html).toContain('Активность')
    expect(html).toContain('ASTER')
    expect(html).not.toContain('Aster testnet')
    expect(html).toContain('Загрузка журнала')
  })

  it('prefers the masked wallet chip over the testnet badge when an account is connected', () => {
    const html = renderToStaticMarkup(<ActivityScreen auth={AUTH} accountMasked="0x1111…1111" />)
    expect(html).toContain('0x1111…1111')
  })

  it('does not invent the environment when no masked account is available', () => {
    expect(renderToStaticMarkup(<ActivityScreen auth={AUTH} />)).not.toContain('Aster testnet')
  })

  it('contains no trading controls or raw journal codes (strictly read-only)', () => {
    const lower = renderToStaticMarkup(<ActivityScreen auth={AUTH} />).toLowerCase()
    for (const forbidden of [
      'close', 'reverse', 'buy', 'sell', 'закрыть', 'перевернуть', 'купить', 'продать',
      'command_key', 'client_order_id', 'account_id', 'private_key', 'nonce', 'payload', 'traceback',
    ]) expect(lower).not.toContain(forbidden)
  })

  it('does not render Buy/Sell/Close action buttons in any state', () => {
    const html = renderToStaticMarkup(<ActivityScreen auth={AUTH} />)
    expect(html.match(/role="tab"/g)?.length ?? 0).toBe(3)
    expect(html.match(/<button/g)?.length ?? 0).toBe(3)
  })
})

describe('dayBucket fixed timezone matrix', () => {
  const originalTz = process.env.TZ
  afterEach(() => {
    if (originalTz === undefined) delete process.env.TZ
    else process.env.TZ = originalTz
  })

  it.each<readonly ['UTC' | 'Europe/Moscow' | 'America/New_York', string, string, ActivityDayBucket, string]>([
    ['UTC', '2026-09-02T13:00:00Z', '2026-09-01T22:30:00Z', 'yesterday', 'UTC 22:30 Sep 1'],
    ['Europe/Moscow', '2026-09-02T13:00:00Z', '2026-09-01T22:30:00Z', 'today', 'MSK 01:30 Sep 2'],
    ['America/New_York', '2026-09-02T13:00:00Z', '2026-09-01T22:30:00Z', 'yesterday', 'EDT 18:30 Sep 1'],
    ['UTC', '2026-09-02T13:00:00Z', '2026-09-01T23:59:59Z', 'yesterday', 'UTC 23:59:59'],
    ['UTC', '2026-09-02T13:00:00Z', '2026-09-02T00:00:00Z', 'today', 'UTC 00:00:00'],
    ['Europe/Moscow', '2026-09-02T13:00:00Z', '2026-09-01T20:59:59Z', 'yesterday', 'MSK 23:59:59'],
    ['Europe/Moscow', '2026-09-02T13:00:00Z', '2026-09-01T21:00:00Z', 'today', 'MSK 00:00:00'],
    ['America/New_York', '2026-09-02T13:00:00Z', '2026-09-02T03:59:59Z', 'yesterday', 'EDT 23:59:59'],
    ['America/New_York', '2026-09-02T13:00:00Z', '2026-09-02T04:00:00Z', 'today', 'EDT 00:00:00'],
    ['UTC', '2026-10-01T00:30:00Z', '2026-09-30T23:30:00Z', 'yesterday', 'UTC month boundary'],
    ['Europe/Moscow', '2026-10-01T12:00:00Z', '2026-09-30T22:30:00Z', 'today', 'MSK 01:30 Oct 1'],
    ['Europe/Moscow', '2026-01-01T12:00:00Z', '2025-12-31T22:00:00Z', 'today', 'MSK 01:00 Jan 1'],
    ['America/New_York', '2026-03-09T12:00:00Z', '2026-03-09T03:59:59Z', 'yesterday', 'EDT 23:59:59 Mar 8'],
    ['America/New_York', '2026-03-09T12:00:00Z', '2026-03-09T04:00:00Z', 'today', 'EDT 00:00:00 Mar 9'],
    ['America/New_York', '2026-03-09T12:00:00Z', '2026-03-08T04:59:59Z', 'earlier', 'EST 23:59:59 Mar 7'],
    ['America/New_York', '2026-11-02T12:00:00Z', '2026-11-02T04:59:59Z', 'yesterday', 'EST 23:59:59 Nov 1'],
    ['America/New_York', '2026-11-02T12:00:00Z', '2026-11-02T05:00:00Z', 'today', 'EST 00:00:00 Nov 2'],
  ])('%s: %s at %s → %s (%s)', (tz, now, iso, bucket) => {
    process.env.TZ = tz
    expect(dayBucket(iso, new Date(now))).toBe(bucket)
  })

  it('keeps the displayed row time on the same local calendar as the bucket', () => {
    const now = new Date('2026-09-02T13:00:00Z')
    const iso = '2026-09-01T22:30:00Z'
    process.env.TZ = 'Europe/Moscow'
    expect(dayBucket(iso, now)).toBe('today')
    expect(formatTime(iso)).toBe('01:30')
    process.env.TZ = 'UTC'
    expect(dayBucket(iso, now)).toBe('yesterday')
    expect(formatTime(iso)).toBe('22:30')
  })
})
