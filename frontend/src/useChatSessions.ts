import { useCallback, useEffect, useState } from 'react'
import { ApiError, sendChat } from './api'
import { loadSessions, newId, saveSessions, type ChatMessage, type ChatSession } from './storage'

const TITLE_MAX = 40
const NEW_CHAT_TITLE = 'Untitled chat'

function emptySession(): ChatSession {
  return { id: newId(), title: NEW_CHAT_TITLE, createdAt: Date.now(), messages: [] }
}

function titleFrom(text: string): string {
  const oneLine = text.replace(/\s+/g, ' ').trim()
  return oneLine.length > TITLE_MAX ? `${oneLine.slice(0, TITLE_MAX - 1)}…` : oneLine
}

interface State {
  sessions: ChatSession[]
  activeId: string
}

function initialState(customerId: string): State {
  const stored = loadSessions(customerId)
  if (stored.sessions.length === 0) {
    const fresh = emptySession()
    return { sessions: [fresh], activeId: fresh.id }
  }
  return { sessions: stored.sessions, activeId: stored.activeId ?? stored.sessions[0]!.id }
}

export interface ChatSessions {
  sessions: ChatSession[]
  active: ChatSession
  /** Ids of sessions with a request in flight. */
  pending: ReadonlySet<string>
  send: (text: string) => void
  retry: (messageId: string) => void
  newChat: () => void
  select: (id: string) => void
  remove: (id: string) => void
}

/**
 * Chat sessions for one signed-in customer, persisted in localStorage. A session id doubles as the backend
 * session id, so reopening a session continues the same conversation while it is still in Redis.
 */
export function useChatSessions(customerId: string, token: string, onUnauthorized: () => void): ChatSessions {
  const [state, setState] = useState<State>(() => initialState(customerId))
  const [pending, setPending] = useState<ReadonlySet<string>>(new Set())

  useEffect(() => {
    saveSessions(customerId, { activeId: state.activeId, sessions: state.sessions })
  }, [customerId, state])

  const updateSession = useCallback((sessionId: string, change: (session: ChatSession) => ChatSession) => {
    setState((prev) => ({
      ...prev,
      sessions: prev.sessions.map((s) => (s.id === sessionId ? change(s) : s)),
    }))
  }, [])

  const setInFlight = useCallback((sessionId: string, inFlight: boolean) => {
    setPending((prev) => {
      const next = new Set(prev)
      if (inFlight) next.add(sessionId)
      else next.delete(sessionId)
      return next
    })
  }, [])

  const deliver = useCallback(
    async (sessionId: string, messageId: string, text: string) => {
      setInFlight(sessionId, true)
      try {
        const reply = await sendChat(token, sessionId, text)
        const answer: ChatMessage = { id: newId(), role: 'assistant', text: reply.answer, agents: reply.agents }
        updateSession(sessionId, (s) => ({ ...s, messages: [...s.messages, answer] }))
      } catch (error) {
        const message = error instanceof ApiError ? error.message : 'Something went wrong. Try again.'
        updateSession(sessionId, (s) => ({
          ...s,
          messages: s.messages.map((m) => (m.id === messageId ? { ...m, error: message } : m)),
        }))
        if (error instanceof ApiError && error.kind === 'unauthorized') onUnauthorized()
      } finally {
        setInFlight(sessionId, false)
      }
    },
    [token, onUnauthorized, updateSession, setInFlight],
  )

  const send = useCallback(
    (rawText: string) => {
      const text = rawText.trim()
      if (!text || pending.has(state.activeId)) return
      const sessionId = state.activeId
      const message: ChatMessage = { id: newId(), role: 'user', text }
      updateSession(sessionId, (s) => ({
        ...s,
        title: s.messages.length === 0 ? titleFrom(text) : s.title,
        messages: [...s.messages, message],
      }))
      void deliver(sessionId, message.id, text)
    },
    [pending, state.activeId, updateSession, deliver],
  )

  const retry = useCallback(
    (messageId: string) => {
      const sessionId = state.activeId
      if (pending.has(sessionId)) return
      const target = state.sessions.find((s) => s.id === sessionId)?.messages.find((m) => m.id === messageId)
      if (!target || target.role !== 'user') return
      updateSession(sessionId, (s) => ({
        ...s,
        messages: s.messages.map((m) => (m.id === messageId ? { id: m.id, role: m.role, text: m.text } : m)),
      }))
      void deliver(sessionId, messageId, target.text)
    },
    [pending, state.activeId, state.sessions, updateSession, deliver],
  )

  const newChat = useCallback(() => {
    setState((prev) => {
      // Reuse the current chat if it is still empty rather than piling up blank ones.
      const current = prev.sessions.find((s) => s.id === prev.activeId)
      if (current && current.messages.length === 0) return prev
      const fresh = emptySession()
      return { sessions: [fresh, ...prev.sessions], activeId: fresh.id }
    })
  }, [])

  const select = useCallback((id: string) => {
    setState((prev) => (prev.sessions.some((s) => s.id === id) ? { ...prev, activeId: id } : prev))
  }, [])

  const remove = useCallback((id: string) => {
    setState((prev) => {
      const remaining = prev.sessions.filter((s) => s.id !== id)
      if (remaining.length === 0) {
        const fresh = emptySession()
        return { sessions: [fresh], activeId: fresh.id }
      }
      return { sessions: remaining, activeId: prev.activeId === id ? remaining[0]!.id : prev.activeId }
    })
  }, [])

  const active = state.sessions.find((s) => s.id === state.activeId) ?? state.sessions[0]!
  return { sessions: state.sessions, active, pending, send, retry, newChat, select, remove }
}
