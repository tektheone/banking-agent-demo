import type { AgentCall } from './api'

export interface ChatMessage {
  id: string
  role: 'user' | 'assistant'
  text: string
  agents?: AgentCall[]
  /** Set on a user message whose request failed, so the UI can offer a retry. */
  error?: string
}

export interface ChatSession {
  /** Also the backend session id (8-64 chars of A-Za-z0-9_-). */
  id: string
  title: string
  createdAt: number
  messages: ChatMessage[]
}

export interface StoredSessions {
  activeId: string | null
  sessions: ChatSession[]
}

export interface AuthState {
  token: string
  customerId: string
  username: string
  /** Epoch milliseconds. */
  expiresAt: number
}

const AUTH_KEY = 'bank-demo.auth'
const sessionsKey = (customerId: string) => `bank-demo.sessions.${customerId}`

export const INTERRUPTED = 'This message was interrupted before an answer arrived.'

export function newId(): string {
  if (typeof crypto !== 'undefined' && typeof crypto.randomUUID === 'function') {
    return crypto.randomUUID()
  }
  return `${Date.now().toString(36)}-${Math.random().toString(36).slice(2, 12)}`.padEnd(8, '0')
}

function readJson(storage: Storage, key: string): unknown {
  try {
    const raw = storage.getItem(key)
    return raw === null ? null : JSON.parse(raw)
  } catch {
    return null
  }
}

function write(storage: Storage, key: string, value: unknown): void {
  try {
    storage.setItem(key, JSON.stringify(value))
  } catch {
    // Storage full or blocked: the chat still works for this page view, it just will not be remembered.
  }
}

function isRecord(value: unknown): value is Record<string, unknown> {
  return typeof value === 'object' && value !== null
}

// The token lives in sessionStorage: it is gone when the tab closes, and it expires after a few minutes anyway.
export function loadAuth(now: number = Date.now()): AuthState | null {
  const raw = readJson(sessionStorage, AUTH_KEY)
  if (!isRecord(raw)) return null
  const { token, customerId, username, expiresAt } = raw
  if (
    typeof token !== 'string' ||
    typeof customerId !== 'string' ||
    typeof username !== 'string' ||
    typeof expiresAt !== 'number' ||
    expiresAt <= now
  ) {
    return null
  }
  return { token, customerId, username, expiresAt }
}

export function saveAuth(auth: AuthState): void {
  write(sessionStorage, AUTH_KEY, auth)
}

export function clearAuth(): void {
  try {
    sessionStorage.removeItem(AUTH_KEY)
  } catch {
    // Nothing to clear.
  }
}

function parseMessage(value: unknown): ChatMessage | null {
  if (!isRecord(value)) return null
  const { id, role, text, agents, error } = value
  if (typeof id !== 'string' || typeof text !== 'string' || (role !== 'user' && role !== 'assistant')) return null
  const message: ChatMessage = { id, role, text }
  if (Array.isArray(agents)) message.agents = agents as AgentCall[]
  if (typeof error === 'string') message.error = error
  return message
}

function parseSession(value: unknown): ChatSession | null {
  if (!isRecord(value)) return null
  const { id, title, createdAt, messages } = value
  if (typeof id !== 'string' || typeof title !== 'string' || typeof createdAt !== 'number' || !Array.isArray(messages)) {
    return null
  }
  const parsed = messages.map(parseMessage).filter((m): m is ChatMessage => m !== null)
  // A request cannot still be in flight after a reload; offer a retry instead of a message with no answer.
  const last = parsed[parsed.length - 1]
  if (last && last.role === 'user' && last.error === undefined) {
    parsed[parsed.length - 1] = { ...last, error: INTERRUPTED }
  }
  return { id, title, createdAt, messages: parsed }
}

export function loadSessions(customerId: string): StoredSessions {
  const raw = readJson(localStorage, sessionsKey(customerId))
  if (!isRecord(raw) || !Array.isArray(raw.sessions)) return { activeId: null, sessions: [] }
  const sessions = raw.sessions.map(parseSession).filter((s): s is ChatSession => s !== null)
  const activeId =
    typeof raw.activeId === 'string' && sessions.some((s) => s.id === raw.activeId) ? raw.activeId : null
  return { activeId, sessions }
}

export function saveSessions(customerId: string, stored: StoredSessions): void {
  write(localStorage, sessionsKey(customerId), stored)
}
