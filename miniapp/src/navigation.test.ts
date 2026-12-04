import { describe, expect, it } from 'vitest'
import {
  currentNested, initialRoute, popNested, pushNested, ROOT_TAB_LABELS, ROOT_TABS, selectTab,
} from './navigation'

describe('app shell navigation', () => {
  it('defines four Russian-labeled root tabs starting on home', () => {
    expect(ROOT_TABS).toEqual(['home', 'positions', 'activity', 'settings'])
    expect(ROOT_TAB_LABELS).toEqual({
      home: 'Главная', positions: 'Позиции', activity: 'Активность', settings: 'Настройки',
    })
    const route = initialRoute()
    expect(route.tab).toBe('home')
    expect(currentNested(route)).toBeUndefined()
    expect(selectTab(route, 'home')).toBe(route)
  })

  it('drops nested stack on tab switch and walks push/pop like Telegram BackButton', () => {
    let route = pushNested(pushNested(initialRoute(), { kind: 'risk' }), { kind: 'notifications' })
    route = selectTab(route, 'activity')
    expect(route).toEqual({ tab: 'activity', nested: [] })

    route = selectTab(initialRoute(), 'settings')
    for (const kind of ['account-builder', 'notifications', 'security', 'help'] as const) {
      route = pushNested(route, { kind })
      expect(currentNested(route)).toEqual({ kind })
      route = popNested(route)
      expect(currentNested(route)).toBeUndefined()
    }
    expect(route.tab).toBe('settings')
    expect(popNested(route)).toBe(route)
  })
})
