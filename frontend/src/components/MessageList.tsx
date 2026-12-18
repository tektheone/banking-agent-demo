import { useEffect, useRef } from 'react'
import type { ChatMessage } from '../storage'
import { AgentPanel } from './AgentPanel'

interface Props {
  messages: ChatMessage[]
  waiting: boolean
  onRetry: (messageId: string) => void
  onPickSuggestion: (text: string) => void
}

const SUGGESTIONS = [
  'What accounts do I have, and what are the balances?',
  'How much did I spend on dining in the last 30 days?',
  'Is my debit card active?',
]

export function MessageList({ messages, waiting, onRetry, onPickSuggestion }: Props) {
  const endRef = useRef<HTMLDivElement>(null)

  useEffect(() => {
    endRef.current?.scrollIntoView?.({ block: 'end' })
  }, [messages, waiting])

  return (
    <div className="transcript" role="log" aria-live="polite" aria-label="Conversation">
      {messages.length === 0 ? (
        <div className="empty">
          <p>Ask about your accounts, transactions, cards or support tickets. This demo is read-only.</p>
          <div className="suggestions">
            {SUGGESTIONS.map((s) => (
              <button key={s} type="button" onClick={() => onPickSuggestion(s)}>
                {s}
              </button>
            ))}
          </div>
        </div>
      ) : null}
      {messages.map((message) => (
        <article key={message.id} className={`message ${message.role}`}>
          <p className="who">{message.role === 'user' ? 'You' : 'Assistant'}</p>
          <p className="text">{message.text}</p>
          {message.role === 'assistant' && message.agents && message.agents.length > 0 ? (
            <AgentPanel agents={message.agents} />
          ) : null}
          {message.error ? (
            <div className="error" role="alert">
              <span>{message.error}</span>
              <button type="button" onClick={() => onRetry(message.id)} disabled={waiting}>
                Retry
              </button>
            </div>
          ) : null}
        </article>
      ))}
      {waiting ? (
        <article className="message assistant" aria-busy="true">
          <p className="who">Assistant</p>
          <p className="text muted">Thinking…</p>
        </article>
      ) : null}
      <div ref={endRef} />
    </div>
  )
}
