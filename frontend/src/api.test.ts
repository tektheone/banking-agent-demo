import { afterEach, describe, expect, it, vi } from 'vitest'
import { ApiError, login, sendChat } from './api'
import { CHAT_OK, LOGIN_OK, jsonResponse, mockFetch, textResponse } from './test/helpers'

afterEach(() => {
  vi.unstubAllGlobals()
})

async function failure(promise: Promise<unknown>): Promise<ApiError> {
  try {
    await promise
  } catch (error) {
    expect(error).toBeInstanceOf(ApiError)
    return error as ApiError
  }
  throw new Error('expected the request to fail')
}

describe('login', () => {
  it('posts the credentials to /api/auth/login and returns the token', async () => {
    const fetchMock = mockFetch(() => jsonResponse(LOGIN_OK))
    await expect(login('avery', 'demo-password')).resolves.toEqual(LOGIN_OK)
    const [url, init] = fetchMock.mock.calls[0]!
    expect(url).toBe('/api/auth/login')
    expect(init.method).toBe('POST')
    expect(JSON.parse(init.body as string)).toEqual({ username: 'avery', password: 'demo-password' })
  })

  it('shows the backend message for bad credentials', async () => {
    mockFetch(() => jsonResponse({ detail: 'Invalid username or password.' }, 401))
    const error = await failure(login('avery', 'nope'))
    expect(error.kind).toBe('unauthorized')
    expect(error.message).toBe('Invalid username or password.')
  })
})

describe('sendChat', () => {
  it('sends the bearer token, session id and message', async () => {
    const fetchMock = mockFetch(() => jsonResponse(CHAT_OK))
    await expect(sendChat('tok', 'session-0001', 'hello')).resolves.toEqual(CHAT_OK)
    const [url, init] = fetchMock.mock.calls[0]!
    expect(url).toBe('/api/chat')
    expect((init.headers as Record<string, string>).Authorization).toBe('Bearer tok')
    expect(JSON.parse(init.body as string)).toEqual({ session_id: 'session-0001', message: 'hello' })
  })

  it.each([
    [401, { detail: 'Token expired.' }, 'unauthorized', /expired/i],
    [429, null, 'rate_limited', /too many requests/i],
    [503, { detail: 'The session store is unavailable.' }, 'unavailable', /session store/i],
    [500, null, 'other', /HTTP 500/],
  ])('maps HTTP %i to a readable error', async (status, body, kind, message) => {
    mockFetch(() => (body ? jsonResponse(body, status) : textResponse('oops', status)))
    const error = await failure(sendChat('tok', 'session-0001', 'hello'))
    expect(error.kind).toBe(kind)
    expect(error.message).toMatch(message)
    expect(error.status).toBe(status)
  })

  it('tells a WAF block (HTML 403) apart from the backend refusing a session (JSON 403)', async () => {
    mockFetch(() => textResponse('<h1>403 Forbidden</h1>', 403))
    expect((await failure(sendChat('tok', 'session-0001', 'x'))).kind).toBe('blocked')

    mockFetch(() => jsonResponse({ detail: 'That session is not available to you.' }, 403))
    const denied = await failure(sendChat('tok', 'session-0001', 'x'))
    expect(denied.kind).toBe('other')
    expect(denied.message).toBe('That session is not available to you.')
  })

  it('reports an unreachable server', async () => {
    vi.stubGlobal('fetch', vi.fn().mockRejectedValue(new TypeError('Failed to fetch')))
    const error = await failure(sendChat('tok', 'session-0001', 'hello'))
    expect(error.kind).toBe('network')
    expect(error.message).toMatch(/cannot reach the server/i)
  })
})
