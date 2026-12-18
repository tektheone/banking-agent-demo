import { describe, expect, it } from 'vitest'
import { INTERRUPTED, loadAuth, loadSessions, newId, saveAuth, saveSessions } from './storage'

describe('auth storage', () => {
  const auth = { token: 't', customerId: 'cust_001', username: 'avery', expiresAt: 10_000 }

  it('round-trips a live token and drops an expired one', () => {
    saveAuth(auth)
    expect(loadAuth(9_999)).toEqual(auth)
    expect(loadAuth(10_000)).toBeNull()
  })

  it('ignores garbage', () => {
    sessionStorage.setItem('bank-demo.auth', '{not json')
    expect(loadAuth()).toBeNull()
  })
})

describe('session storage', () => {
  it('keeps each customer apart', () => {
    saveSessions('cust_001', { activeId: 'a', sessions: [{ id: 'a', title: 'A', createdAt: 1, messages: [] }] })
    expect(loadSessions('cust_001').sessions).toHaveLength(1)
    expect(loadSessions('cust_002').sessions).toHaveLength(0)
  })

  it('marks a trailing unanswered user message as interrupted so it can be retried', () => {
    saveSessions('cust_001', {
      activeId: 's',
      sessions: [{ id: 's', title: 'S', createdAt: 1, messages: [{ id: 'm', role: 'user', text: 'hi' }] }],
    })
    expect(loadSessions('cust_001').sessions[0]!.messages[0]!.error).toBe(INTERRUPTED)
  })

  it('survives corrupt data and falls back to the first session when the active id is unknown', () => {
    localStorage.setItem('bank-demo.sessions.cust_001', 'nope')
    expect(loadSessions('cust_001')).toEqual({ activeId: null, sessions: [] })
    saveSessions('cust_001', { activeId: 'missing', sessions: [{ id: 'a', title: 'A', createdAt: 1, messages: [] }] })
    expect(loadSessions('cust_001').activeId).toBeNull()
  })
})

describe('newId', () => {
  it('produces ids the backend accepts (8-64 chars of A-Za-z0-9_-)', () => {
    expect(newId()).toMatch(/^[A-Za-z0-9_-]{8,64}$/)
  })
})
