// @vitest-environment jsdom
import '@testing-library/jest-dom/vitest'
import { afterEach, describe, expect, it, vi } from 'vitest'
import { cleanup, render, screen } from '@testing-library/react'
import { AUTH, makePosition, makePositionPage } from '../test/fixtures'
import { api, ApiError } from './api'
import { railSpeaks, type LiveSnapshot } from './live'
import { MiniAppResources } from './resources'
import { PositionsScreen } from './screens/PositionsScreen'

const STALE: LiveSnapshot = { health: 'stale', revision: 9, lastUpdatedAt: Date.now() - 30_000, retrying: true }
const HEALTHY: LiveSnapshot = { health: 'live', revision: 9, lastUpdatedAt: Date.now(), retrying: false }
const page = (is_stale = false) => makePositionPage({ positions: [makePosition()], count: 1, is_stale })

function outageResources(health: 'stale' | 'live'): MiniAppResources {
  const resources = new MiniAppResources(AUTH, `outage-voice-${health}`)
  resources.getLiveSnapshot = () => (health === 'stale' ? STALE : HEALTHY)
  return resources
}

async function withFailedRead(resources: MiniAppResources, withData: boolean) {
  if (withData) resources.publishConfirmed('positions', page())
  vi.spyOn(api, 'positions').mockRejectedValue(new ApiError(0, 'network_error', 'offline'))
  await resources.refresh('positions', 'strong').catch(() => {})
  expect(resources.getSnapshot('positions').error).not.toBeNull()
}

afterEach(() => { cleanup(); vi.restoreAllMocks() })

describe('опоткнувшийся транспорт говорит один раз', () => {
  it('rail сообщает о разрыве, экран не повторяет плашку', async () => {
    const resources = outageResources('stale')
    await withFailedRead(resources, true)
    render(<PositionsScreen auth={AUTH} resources={resources} />)
    expect(screen.getByText(/BTCUSDT/)).toBeInTheDocument()
    expect(screen.queryByText(/Проверьте интернет/i)).toBeNull()
  })

  it('без rail ошибка чтения объясняется плашкой', async () => {
    const resources = outageResources('live')
    await withFailedRead(resources, true)
    render(<PositionsScreen auth={AUTH} resources={resources} />)
    expect(screen.getByText(/Проверьте интернет/i)).toBeInTheDocument()
  })

  it('когда показывать нечего, плашка остаётся единственным объяснением', async () => {
    const resources = outageResources('stale')
    await withFailedRead(resources, false)
    render(<PositionsScreen auth={AUTH} resources={resources} />)
    expect(screen.getByText(/Проверьте интернет/i)).toBeInTheDocument()
  })
})

describe('railSpeaks', () => {
  it('молчит на переподключении и на здоровом канале', () => {
    expect(railSpeaks({ ...HEALTHY, health: 'reconnecting' }, true)).toBe(false)
    expect(railSpeaks(HEALTHY, true)).toBe(false)
  })

  it('не забирает у экрана ошибку, когда данных нет', () => {
    expect(railSpeaks(STALE, false)).toBe(false)
    expect(railSpeaks(STALE, true)).toBe(true)
  })
})

describe('предупреждение о снимке не повторяет rail', () => {
  it('при разрыве говорит только rail, карточка не скрывает реальный стоп', () => {
    const resources = outageResources('stale')
    resources.publishConfirmed('positions', page())
    render(<PositionsScreen auth={AUTH} resources={resources} />)
    expect(screen.queryByText(/Снимок позиций не обновляется/i)).toBeNull()
    expect(screen.queryByText('Статус стопа не обновлён')).toBeNull()
    expect(screen.getByText(/подтверждён/)).toBeInTheDocument()
  })

  it('снимок, признанный устаревшим движком, говорит сам', () => {
    const resources = outageResources('live')
    resources.publishConfirmed('positions', page(true))
    render(<PositionsScreen auth={AUTH} resources={resources} />)
    expect(screen.getByText(/Снимок позиций не обновляется/i)).toBeInTheDocument()
  })

  it('во время разрыва движковый флаг уступает место rail', () => {
    const resources = outageResources('stale')
    resources.publishConfirmed('positions', page(true))
    render(<PositionsScreen auth={AUTH} resources={resources} />)
    expect(screen.queryByText(/Снимок позиций не обновляется/i)).toBeNull()
  })
})
