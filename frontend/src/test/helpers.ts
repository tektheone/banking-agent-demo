import { vi } from 'vitest'

export function jsonResponse(body: unknown, status = 200): Response {
  return new Response(JSON.stringify(body), { status, headers: { 'Content-Type': 'application/json' } })
}

export function textResponse(body: string, status: number): Response {
  return new Response(body, { status, headers: { 'Content-Type': 'text/html' } })
}

type Handler = (url: string, init: RequestInit) => Response | Promise<Response>

/** Replace fetch with a handler and return the mock so tests can inspect calls. */
export function mockFetch(handler: Handler) {
  const mock = vi.fn((url: string, init: RequestInit) => Promise.resolve(handler(url, init)))
  vi.stubGlobal('fetch', mock)
  return mock
}

export const LOGIN_OK = { access_token: 'tok-123', token_type: 'bearer', expires_in: 900, customer_id: 'cust_001' }

export const CHAT_OK = {
  session_id: 'ignored',
  answer: 'You have three accounts.',
  agents: [
    {
      agent: 'accounts',
      request: 'List my accounts.',
      ok: true,
      tools: [{ tool: 'list_accounts', arguments: {}, ok: true }],
    },
    {
      agent: 'transactions',
      request: 'Dining spend, last 30 days.',
      ok: false,
      tools: [{ tool: 'get_spending_summary', arguments: { category: 'dining' }, ok: false }],
    },
  ],
}
