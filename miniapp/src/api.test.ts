import { afterEach, describe, expect, it, vi } from 'vitest'
import { api, ApiError, type AuthContext } from './api'
import { makeDashboard, makeSession } from '../test/fixtures'

const auth: AuthContext = { initData: 'signed-data', devUserId: 42 }
const sessionDto = makeSession({ user_id: 42, account_connected: true, connection_state: 'connected' })
const dashboardDto = makeDashboard()
const onboardedDto = {
  account_id: 'tg-42', account_masked: '0xAA…BB', signer_masked: '0x11…22',
  builder_name: 'copytradeaster', max_fee_rate: '0.0001', position_mode: 'ONE_WAY',
  available_usdt: '100', agent_expires_at_ms: 2_000_000_000_000, paused: true,
} as const

function mockFetch(impl: (url?: string, init?: RequestInit) => Promise<Response>) {
  const fetchMock = vi.fn(impl)
  vi.stubGlobal('fetch', fetchMock)
  return fetchMock
}

const callHeaders = (mock: ReturnType<typeof mockFetch>, index: number) =>
  ((mock.mock.calls[index]?.[1] ?? {}) as RequestInit).headers as Record<string, string>

const abortableFetch = (delayMs = 0) =>
  mockFetch((_u, init) => new Promise<Response>((_, reject) => {
    init?.signal?.addEventListener('abort', () => {
      const fire = () => reject(Object.assign(new Error('aborted'), { name: 'AbortError' }))
      if (delayMs > 0) setTimeout(fire, delayMs)
      else fire()
    })
  }))

afterEach(() => { vi.unstubAllGlobals(); vi.useRealTimers() })

describe('api client', () => {
  it('sends initData and dev headers and omits dev header without devUserId', async () => {
    const fetchMock = mockFetch(async () => Response.json(sessionDto))
    expect(await api.session(auth)).toEqual(sessionDto)
    expect(callHeaders(fetchMock, 0)).toMatchObject({
      'X-Telegram-Init-Data': 'signed-data', 'X-Dev-User-Id': '42', 'Content-Type': 'application/json',
    })
    await api.session({ initData: 'x' })
    expect(callHeaders(fetchMock, 1)['X-Dev-User-Id']).toBeUndefined()
  })

  it('maps JSON and non-JSON server error payloads to typed ApiError', async () => {
    mockFetch(async () => Response.json({ error: 'owner_conflict', message: 'уже подключён' }, { status: 400 }))
    const err = await api.session(auth).catch((e: unknown) => e)
    expect(err).toBeInstanceOf(ApiError)
    expect(err).toMatchObject({ code: 'owner_conflict', status: 400, message: 'уже подключён' })

    mockFetch(async () => new Response('boom', { status: 500 }))
    await expect(api.dashboard(auth)).rejects.toMatchObject({ code: 'unclassified_error' })
  })

  it.each([null, {}, [], 'ok', 7, true, { message: 'oops' }])(
    'fails closed on unexpected JSON shape: %j',
    async (payload) => {
      mockFetch(async () => Response.json(payload))
      await expect(api.dashboard(auth)).rejects.toMatchObject({ code: 'invalid_response', status: 200 })
    },
  )

  it('fails closed on non-JSON 200, malformed nested rows, and invalid closed enums', async () => {
    mockFetch(async () => new Response('not-json', { status: 200 }))
    await expect(api.dashboard(auth)).rejects.toMatchObject({ code: 'invalid_response', status: 200 })

    mockFetch(async () => Response.json({ positions: [{}], count: 1, system_state: 'ready', is_stale: false }))
    await expect(api.positions(auth)).rejects.toMatchObject({ code: 'invalid_response' })

    mockFetch(async () => Response.json({ ...sessionDto, access_state: 'BOGUS' }))
    await expect(api.session(auth)).rejects.toMatchObject({ code: 'invalid_response' })
  })

  it('maps transport failures to network_error', async () => {
    mockFetch(async () => { throw new TypeError('offline') })
    await expect(api.pause(auth)).rejects.toMatchObject({ code: 'network_error', status: 0 })
  })

  it('encodes resume, dashboard refresh, builderRecover and builderResumeAttempt payloads', async () => {
    const fetchMock = mockFetch(async (url) => {
      if (url?.endsWith('/resume')) return Response.json({ ...dashboardDto, copy_state: 'active' })
      if (url?.endsWith('/dashboard')) return Response.json(dashboardDto)
      if (url?.endsWith('/builder/recover')) return Response.json(sessionDto)
      return Response.json(onboardedDto)
    })

    await api.resume(auth, { token: 'tok', action: 'resume', account_id: 'tg-1' })
    expect(JSON.parse(String(fetchMock.mock.calls[0]?.[1]?.body))).toEqual({
      confirmation: { token: 'tok', action: 'resume', account_id: 'tg-1' },
    })

    await api.dashboard(auth, true)
    expect(JSON.parse(String(fetchMock.mock.calls[1]?.[1]?.body))).toEqual({ refresh: true })

    expect((await api.builderRecover(auth)).connection_state).toBe('connected')
    expect(fetchMock.mock.calls[2]?.[0]).toBe('/miniapp/api/builder/recover')

    expect((await api.builderResumeAttempt(auth)).account_id).toBe('tg-42')
    expect(fetchMock.mock.calls[3]?.[0]).toBe('/miniapp/api/builder/resume-attempt')
    expect(JSON.parse(String(fetchMock.mock.calls[3]?.[1]?.body))).toEqual({})
  })

  it('aborts on timeout for both fetch and stalled response body', async () => {
    vi.useFakeTimers()
    abortableFetch()
    const p1 = api.dashboard(auth, false, { timeoutMs: 100 })
    vi.advanceTimersByTime(150)
    const err1 = (await p1.catch((e: unknown) => e)) as ApiError
    expect(err1.code).toBe('timeout_error')
    expect(err1.message).toContain('истекло')

    mockFetch(async () => ({ ok: true, status: 200, json: () => new Promise<unknown>(() => {}) } as Response))
    const p2 = api.dashboard(auth, false, { timeoutMs: 100 }).catch((e: unknown) => e)
    await vi.advanceTimersByTimeAsync(150)
    expect((await p2) as ApiError).toMatchObject({ code: 'timeout_error' })
  })

  it('removes caller abort listener on success and preserves timeout vs external-abort precedence', async () => {
    const c = new AbortController()
    const add = vi.spyOn(c.signal, 'addEventListener')
    const remove = vi.spyOn(c.signal, 'removeEventListener')
    mockFetch(async () => Response.json(dashboardDto))
    await api.dashboard(auth, false, { signal: c.signal })
    expect(add).toHaveBeenCalledWith('abort', expect.any(Function), { once: true })
    expect(remove).toHaveBeenCalledWith('abort', expect.any(Function))

    vi.useFakeTimers()
    const ext1 = new AbortController()
    abortableFetch()
    const p1 = api.dashboard(auth, false, { timeoutMs: 100, signal: ext1.signal })
    vi.advanceTimersByTime(100)
    ext1.abort()
    await expect(p1).rejects.toMatchObject({ code: 'timeout_error' })

    const ext2 = new AbortController()
    abortableFetch(20)
    const p2 = api.dashboard(auth, false, { timeoutMs: 10, signal: ext2.signal }).catch((e: unknown) => e)
    ext2.abort()
    await vi.advanceTimersByTimeAsync(40)
    expect(await p2).toMatchObject({ code: 'aborted' })
  })
})
