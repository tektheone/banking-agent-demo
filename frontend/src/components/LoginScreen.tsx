import { useState, type FormEvent } from 'react'
import { ApiError, login } from '../api'
import { DEMO_CUSTOMERS, displayName } from '../customers'
import type { AuthState } from '../storage'

interface Props {
  onSignedIn: (auth: AuthState) => void
  /** Shown above the form, e.g. after a session expired. */
  notice?: string | null
}

export function LoginScreen({ onSignedIn, notice }: Props) {
  const [username, setUsername] = useState(DEMO_CUSTOMERS[0]!.username)
  const [password, setPassword] = useState('')
  const [busy, setBusy] = useState(false)
  const [error, setError] = useState<string | null>(null)

  async function submit(event: FormEvent) {
    event.preventDefault()
    if (busy) return
    setBusy(true)
    setError(null)
    try {
      const reply = await login(username, password)
      onSignedIn({
        token: reply.access_token,
        customerId: reply.customer_id,
        username,
        expiresAt: Date.now() + reply.expires_in * 1000,
      })
    } catch (e) {
      setError(e instanceof ApiError ? e.message : 'Sign in failed. Try again.')
      setBusy(false)
    }
  }

  return (
    <main className="login">
      <form className="login-card" onSubmit={submit}>
        <h1>Banking assistant</h1>
        <p className="muted">Demo sign in. Pick a seeded customer; every customer shares the demo password.</p>
        {notice ? (
          <p className="notice" role="status">
            {notice}
          </p>
        ) : null}
        <label htmlFor="username">Customer</label>
        <select id="username" autoComplete="username" value={username} onChange={(e) => setUsername(e.target.value)} disabled={busy}>
          {DEMO_CUSTOMERS.map((c) => (
            <option key={c.username} value={c.username}>
              {displayName(c.username)} ({c.customerId})
            </option>
          ))}
        </select>
        <label htmlFor="password">Password</label>
        <input
          id="password"
          type="password"
          autoComplete="current-password"
          value={password}
          onChange={(e) => setPassword(e.target.value)}
          disabled={busy}
          required
        />
        <p className="hint">
          The demo password is <code>DEMO_PASSWORD</code> from <code>.env</code> (default <code>demo-password</code>,
          see the README).
        </p>
        {error ? (
          <p className="error" role="alert">
            {error}
          </p>
        ) : null}
        <button type="submit" className="primary" disabled={busy || password === ''}>
          {busy ? 'Signing in…' : 'Sign in'}
        </button>
      </form>
    </main>
  )
}
