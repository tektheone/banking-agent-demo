import { useState, type FormEvent, type KeyboardEvent } from 'react'

export const MAX_MESSAGE_CHARS = 4000

interface Props {
  disabled: boolean
  onSend: (text: string) => void
  /** Text to place in the box (from a suggestion), with a counter so the same text can be picked twice. */
  draft: { text: string; nonce: number }
}

export function Composer({ disabled, onSend, draft }: Props) {
  const [text, setText] = useState('')
  const [seenNonce, setSeenNonce] = useState(draft.nonce)

  // Adopt a newly picked suggestion during render (the React-recommended alternative to an effect).
  if (draft.nonce !== seenNonce) {
    setSeenNonce(draft.nonce)
    setText(draft.text)
  }

  function submit(event?: FormEvent) {
    event?.preventDefault()
    if (disabled || text.trim() === '') return
    onSend(text)
    setText('')
  }

  function onKeyDown(event: KeyboardEvent<HTMLTextAreaElement>) {
    if (event.key === 'Enter' && !event.shiftKey) {
      event.preventDefault()
      submit()
    }
  }

  return (
    <form className="composer" onSubmit={submit}>
      <label htmlFor="message" className="sr-only">
        Message
      </label>
      <textarea
        id="message"
        rows={2}
        value={text}
        maxLength={MAX_MESSAGE_CHARS}
        placeholder="Ask about your accounts…  (Enter to send, Shift+Enter for a new line)"
        onChange={(e) => setText(e.target.value)}
        onKeyDown={onKeyDown}
      />
      <button type="submit" className="primary" disabled={disabled || text.trim() === ''}>
        {disabled ? 'Waiting…' : 'Send'}
      </button>
    </form>
  )
}
