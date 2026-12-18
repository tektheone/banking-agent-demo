import { useCallback, useState } from 'react'
import { ChatView } from './components/ChatView'
import { LoginScreen } from './components/LoginScreen'
import { clearAuth, loadAuth, saveAuth, type AuthState } from './storage'

const EXPIRED = 'Your session expired. Sign in again; your chats are still here.'

export default function App() {
  const [auth, setAuth] = useState<AuthState | null>(() => loadAuth())
  const [notice, setNotice] = useState<string | null>(null)

  const signedIn = useCallback((next: AuthState) => {
    saveAuth(next)
    setNotice(null)
    setAuth(next)
  }, [])

  const signOut = useCallback(() => {
    clearAuth()
    setNotice(null)
    setAuth(null)
  }, [])

  const expired = useCallback(() => {
    clearAuth()
    setNotice(EXPIRED)
    setAuth(null)
  }, [])

  if (!auth) return <LoginScreen onSignedIn={signedIn} notice={notice} />
  // Keyed by customer so switching users never shows another customer's chats.
  return <ChatView key={auth.customerId} auth={auth} onSignOut={signOut} onUnauthorized={expired} />
}
