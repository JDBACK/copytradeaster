import { describe, expect, it } from 'vitest'
import { renderToStaticMarkup } from 'react-dom/server'
import { makeDashboard, noop } from '../test/fixtures'
import { SettingsView } from './screens/SettingsScreen'
import { notificationsValue, systemStatusValue } from './settingsView'

const dash = (o = {}) => makeDashboard({
  copy_state: 'active', account_masked: '0x3c45…F975', open_positions: 0,
  snapshot_captured_at: '2026-09-02T12:00:00+00:00', ...o,
})

describe('systemStatusValue & notificationsValue', () => {
  const SNAPSHOT = '2026-09-02T12:00:00+00:00'

  it('reads «Всё работает» only for ready with a captured snapshot', () => {
    expect(systemStatusValue('ready', SNAPSHOT)).toEqual({ label: 'Всё работает', tone: 'success' })
  })

  it('shows «Ожидание данных» for ready without a snapshot (missing/null/empty)', () => {
    for (const snapshot of [undefined, null, '']) {
      expect(systemStatusValue('ready', snapshot)).toEqual({ label: 'Ожидание данных', tone: 'muted' })
    }
  })

  it('keeps stale honest even when a snapshot exists', () => {
    expect(systemStatusValue('stale', SNAPSHOT)).toEqual({ label: 'Данные устарели', tone: 'warning' })
    expect(systemStatusValue('degraded', SNAPSHOT)).toEqual({ label: 'Требует проверки', tone: 'warning' })
    expect(systemStatusValue('blocked', SNAPSHOT).tone).toBe('danger')
    expect(systemStatusValue('unknown', SNAPSHOT).tone).toBe('muted')
  })

  it('maps the dashboard flag to Включены/Отключены', () => {
    expect(notificationsValue(true)).toEqual({ label: 'Включены', tone: 'success' })
    expect(notificationsValue(false)).toEqual({ label: 'Отключены', tone: 'muted' })
  })
})

describe('SettingsView render', () => {
  it('renders all capability rows with sections in the reference order', () => {
    const html = renderToStaticMarkup(<SettingsView dashboard={dash()} accountMasked="0x3c45…F975" onOpen={noop} environment="testnet" />)
    for (const text of [
      'Настройки', 'Настройки копирования', 'Риск на сделку', 'Уведомления', 'Статус подключения',
      'Подключение и безопасность', 'Подключение Aster', 'Безопасность', 'Поддержка', 'Помощь', 'Среда', 'Aster testnet',
    ]) expect(html).toContain(text)
  })

  it('derives values from the authoritative dashboard DTO, not hardcode', () => {
    const html = renderToStaticMarkup(<SettingsView dashboard={dash()} accountMasked={null} onOpen={noop} />)
    for (const text of ['1%', 'Включены', 'Всё работает', '0x3c45…F975']) expect(html).toContain(text)
  })

  it('never paints stale/degraded as «Всё работает»', () => {
    const html = renderToStaticMarkup(<SettingsView dashboard={dash({ system_state: 'stale' })} accountMasked={null} onOpen={noop} />)
    expect(html).toContain('Данные устарели')
    expect(html).not.toContain('Всё работает')
  })

  it('never claims «Всё работает» for ready without a captured snapshot', () => {
    const html = renderToStaticMarkup(<SettingsView dashboard={dash({ snapshot_captured_at: null })} accountMasked={null} onOpen={noop} />)
    expect(html).toContain('Ожидание данных')
    expect(html).not.toContain('Всё работает')
  })

  it('shows the neutral Builder state, not «Проверено»', () => {
    expect(renderToStaticMarkup(<SettingsView dashboard={dash()} accountMasked="0x3c45…F975" onOpen={noop} />)).not.toContain('Проверено')
  })

  it('gives chevrons (buttons) only to the six navigable rows', () => {
    const html = renderToStaticMarkup(<SettingsView dashboard={dash()} accountMasked={null} onOpen={noop} />)
    expect(html.match(/<button[^>]*class="settings-row"/g) ?? []).toHaveLength(6)
    expect(html).toContain('class="settings-row"')
  })

  it('keeps the environment row static without a chevron', () => {
    const html = renderToStaticMarkup(<SettingsView dashboard={dash()} accountMasked={null} onOpen={noop} />)
    expect(html).toContain('Среда')
    expect(html).toContain('Не определена')
    expect(html).not.toContain('Aster testnet')
  })

  it('keeps copying summary on Home and exposes settings row labels', () => {
    const html = renderToStaticMarkup(<SettingsView dashboard={dash()} accountMasked={null} onOpen={noop} />)
    expect(html).not.toContain('aria-label="Копирование: Включено"')
    expect(html).toContain('Риск на сделку')
    expect(html).toContain('Уведомления в Telegram')
  })

  it('leaks no internal identifiers into the markup', () => {
    const lower = renderToStaticMarkup(<SettingsView dashboard={dash()} accountMasked={null} onOpen={noop} />).toLowerCase()
    for (const key of ['account_id', 'command_key', 'client_order_id', 'private_key', 'nonce', 'payload']) expect(lower).not.toContain(key)
  })
})
