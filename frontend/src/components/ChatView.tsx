import { useState } from 'react'
import { useChatSessions } from '../useChatSessions'
import { displayName } from '../customers'
import type { AuthState } from '../storage'
import { Composer } from './Composer'
import { MessageList } from './MessageList'

interface Props {
  auth: AuthState
  onSignOut: () => void
  onUnauthorized: () => void
}

export function ChatView({ auth, onSignOut, onUnauthorized }: Props) {
  const chat = useChatSessions(auth.customerId, auth.token, onUnauthorized)
  const [draft, setDraft] = useState({ text: '', nonce: 0 })
  const waiting = chat.pending.has(chat.active.id)

  return (
    <div className="shell">
      <header className="topbar">
        <h1>Banking assistant</h1>
        <div className="who-am-i">
          <span>
            {displayName(auth.username)} <span className="muted">({auth.customerId})</span>
          </span>
          <button type="button" onClick={onSignOut}>
            Sign out
          </button>
        </div>
      </header>
      <aside className="sidebar" aria-label="Chat sessions">
        <button type="button" className="primary" onClick={chat.newChat}>
          New chat
        </button>
        <ul>
          {chat.sessions.map((session) => (
            <li key={session.id} className={session.id === chat.active.id ? 'active' : undefined}>
              <button
                type="button"
                className="session-link"
                aria-current={session.id === chat.active.id ? 'true' : undefined}
                onClick={() => chat.select(session.id)}
              >
                {session.title}
              </button>
              <button
                type="button"
                className="session-delete"
                aria-label={`Delete chat ${session.title}`}
                onClick={() => chat.remove(session.id)}
              >
                ×
              </button>
            </li>
          ))}
        </ul>
      </aside>
      <main className="chat">
        <MessageList
          messages={chat.active.messages}
          waiting={waiting}
          onRetry={chat.retry}
          onPickSuggestion={(text) => setDraft((d) => ({ text, nonce: d.nonce + 1 }))}
        />
        <Composer disabled={waiting} onSend={chat.send} draft={draft} />
      </main>
    </div>
  )
}
