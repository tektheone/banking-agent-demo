import { render, screen, waitFor, within } from '@testing-library/react'
import userEvent from '@testing-library/user-event'
import { afterEach, describe, expect, it, vi } from 'vitest'
import App from './App'
import { CHAT_OK, LOGIN_OK, jsonResponse, mockFetch } from './test/helpers'

afterEach(() => {
  vi.unstubAllGlobals()
})

async function signIn(user: ReturnType<typeof userEvent.setup>) {
  await user.type(screen.getByLabelText('Password'), 'demo-password')
  await user.click(screen.getByRole('button', { name: 'Sign in' }))
  await screen.findByRole('log', { name: 'Conversation' })
}

async function ask(user: ReturnType<typeof userEvent.setup>, text: string) {
  await user.type(screen.getByLabelText('Message'), text)
  await user.click(screen.getByRole('button', { name: 'Send' }))
}

function apiMock(chat: () => Response | Promise<Response> = () => jsonResponse(CHAT_OK)) {
  return mockFetch((url) => (url === '/api/auth/login' ? jsonResponse(LOGIN_OK) : chat()))
}

describe('login', () => {
  it('lists the seeded customers and signs in', async () => {
    const user = userEvent.setup()
    const fetchMock = apiMock()
    render(<App />)

    const options = within(screen.getByLabelText('Customer')).getAllByRole('option')
    expect(options.map((o) => o.textContent)).toEqual([
      'Avery (cust_001)',
      'Jordan (cust_002)',
      'Riley (cust_003)',
      'Morgan (cust_004)',
      'Casey (cust_005)',
    ])
    await user.selectOptions(screen.getByLabelText('Customer'), 'jordan')
    await signIn(user)

    expect(JSON.parse(fetchMock.mock.calls[0]![1].body as string)).toEqual({
      username: 'jordan',
      password: 'demo-password',
    })
    expect(screen.getByText('(cust_001)')).toBeInTheDocument()
  })

  it('shows an error and stays on the form when the password is wrong', async () => {
    const user = userEvent.setup()
    mockFetch(() => jsonResponse({ detail: 'Invalid username or password.' }, 401))
    render(<App />)

    await user.type(screen.getByLabelText('Password'), 'wrong')
    await user.click(screen.getByRole('button', { name: 'Sign in' }))

    expect(await screen.findByRole('alert')).toHaveTextContent('Invalid username or password.')
    expect(screen.getByRole('button', { name: 'Sign in' })).toBeEnabled()
  })

  it('does not allow submitting an empty password', () => {
    apiMock()
    render(<App />)
    expect(screen.getByRole('button', { name: 'Sign in' })).toBeDisabled()
  })
})

describe('chat', () => {
  it('shows a loading state, then the answer with the agents and tools behind it', async () => {
    const user = userEvent.setup()
    let release: (r: Response) => void = () => {}
    apiMock(() => new Promise<Response>((resolve) => (release = resolve)))
    render(<App />)
    await signIn(user)

    await ask(user, 'What accounts do I have?')
    expect(screen.getByText('Thinking…')).toBeInTheDocument()
    expect(screen.getByRole('button', { name: 'Waiting…' })).toBeDisabled()
    expect(screen.getByText('What accounts do I have?', { selector: '.message .text' })).toBeInTheDocument()

    release(jsonResponse(CHAT_OK))
    expect(await screen.findByText('You have three accounts.')).toBeInTheDocument()
    expect(screen.queryByText('Thinking…')).not.toBeInTheDocument()

    const toggle = screen.getByRole('button', { name: /2 agents · 2 tool calls/ })
    expect(toggle).toHaveAttribute('aria-expanded', 'false')
    expect(screen.queryByText('list_accounts')).not.toBeInTheDocument()

    await user.click(toggle)
    expect(toggle).toHaveAttribute('aria-expanded', 'true')
    expect(screen.getByText('Accounts agent')).toBeInTheDocument()
    expect(screen.getByText('Transactions agent')).toBeInTheDocument()
    expect(screen.getByText('list_accounts')).toBeInTheDocument()
    expect(screen.getByText('{"category":"dining"}')).toBeInTheDocument()
    expect(screen.getByText('failed', { selector: '.agent-list > li:nth-child(2) .agent-head .badge' })).toBeInTheDocument()

    await user.click(toggle)
    expect(screen.queryByText('list_accounts')).not.toBeInTheDocument()
  })

  it('sends the bearer token and a stable session id for the whole conversation', async () => {
    const user = userEvent.setup()
    const fetchMock = apiMock()
    render(<App />)
    await signIn(user)

    await ask(user, 'first')
    await screen.findByText('You have three accounts.')
    await ask(user, 'second')
    await waitFor(() => expect(fetchMock).toHaveBeenCalledTimes(3))

    const chatCalls = fetchMock.mock.calls.filter(([url]) => url === '/api/chat')
    const bodies = chatCalls.map(([, init]) => JSON.parse(init.body as string))
    expect(bodies.map((b) => b.message)).toEqual(['first', 'second'])
    expect(bodies[0].session_id).toBe(bodies[1].session_id)
    expect(bodies[0].session_id).toMatch(/^[A-Za-z0-9_-]{8,64}$/)
    expect((chatCalls[0]![1].headers as Record<string, string>).Authorization).toBe('Bearer tok-123')
  })

  it('shows an error on the message and retries it', async () => {
    const user = userEvent.setup()
    let calls = 0
    apiMock(() => (++calls === 1 ? jsonResponse({ detail: 'The language model service failed.' }, 502) : jsonResponse(CHAT_OK)))
    render(<App />)
    await signIn(user)

    await ask(user, 'hello there')
    expect(await screen.findByRole('alert')).toHaveTextContent('The language model service failed.')

    await user.click(screen.getByRole('button', { name: 'Retry' }))
    expect(await screen.findByText('You have three accounts.')).toBeInTheDocument()
    expect(screen.queryByRole('alert')).not.toBeInTheDocument()
    expect(screen.getAllByText('hello there', { selector: '.message .text' })).toHaveLength(1)
  })

  it('shows a rate limit message', async () => {
    const user = userEvent.setup()
    apiMock(() => new Response('slow down', { status: 429 }))
    render(<App />)
    await signIn(user)

    await ask(user, 'hello')
    expect(await screen.findByRole('alert')).toHaveTextContent(/too many requests/i)
  })

  it('sends on Enter and keeps a new line on Shift+Enter', async () => {
    const user = userEvent.setup()
    const fetchMock = apiMock()
    render(<App />)
    await signIn(user)

    await user.type(screen.getByLabelText('Message'), 'line one{Shift>}{Enter}{/Shift}line two{Enter}')
    await screen.findByText('You have three accounts.')
    const body = JSON.parse(fetchMock.mock.calls.at(-1)![1].body as string)
    expect(body.message).toBe('line one\nline two')
  })

  it('fills the box from a suggestion', async () => {
    const user = userEvent.setup()
    apiMock()
    render(<App />)
    await signIn(user)

    await user.click(screen.getByRole('button', { name: 'Is my debit card active?' }))
    expect(screen.getByLabelText('Message')).toHaveValue('Is my debit card active?')
  })

  it('returns to the sign-in screen when the token is rejected, keeping the chats', async () => {
    const user = userEvent.setup()
    apiMock(() => jsonResponse({ detail: 'Token expired.' }, 401))
    render(<App />)
    await signIn(user)

    await ask(user, 'hello')
    expect(await screen.findByRole('status')).toHaveTextContent(/session expired/i)

    await user.type(screen.getByLabelText('Password'), 'demo-password')
    await user.click(screen.getByRole('button', { name: 'Sign in' }))
    expect(await screen.findByText('hello', { selector: '.message .text' })).toBeInTheDocument()
  })
})

describe('sessions', () => {
  it('persists chats in the browser and restores them on reload', async () => {
    const user = userEvent.setup()
    apiMock()
    const first = render(<App />)
    await signIn(user)
    await ask(user, 'What accounts do I have?')
    await screen.findByText('You have three accounts.')
    first.unmount()

    render(<App />) // the token is still in sessionStorage, so this goes straight to the chat
    expect(await screen.findByText('You have three accounts.')).toBeInTheDocument()
    expect(screen.getByText('What accounts do I have?', { selector: '.session-link' })).toBeInTheDocument()
  })

  it('starts, switches and deletes chats', async () => {
    const user = userEvent.setup()
    apiMock()
    render(<App />)
    await signIn(user)

    await ask(user, 'first question')
    await screen.findByText('You have three accounts.')
    await user.click(screen.getByRole('button', { name: 'New chat' }))
    expect(screen.queryByText('first question', { selector: '.message .text' })).not.toBeInTheDocument()

    await ask(user, 'second question')
    await screen.findByText('You have three accounts.')
    const sidebar = screen.getByRole('complementary', { name: 'Chat sessions' })
    expect(within(sidebar).getAllByRole('listitem')).toHaveLength(2)

    await user.click(within(sidebar).getByRole('button', { name: 'first question' }))
    expect(screen.getByText('first question', { selector: '.message .text' })).toBeInTheDocument()

    await user.click(within(sidebar).getByRole('button', { name: 'Delete chat first question' }))
    expect(within(sidebar).getAllByRole('listitem')).toHaveLength(1)
    expect(screen.getByText('second question', { selector: '.message .text' })).toBeInTheDocument()
  })

  it('does not pile up empty chats when New chat is pressed twice', async () => {
    const user = userEvent.setup()
    apiMock()
    render(<App />)
    await signIn(user)

    await user.click(screen.getByRole('button', { name: 'New chat' }))
    await user.click(screen.getByRole('button', { name: 'New chat' }))
    const sidebar = screen.getByRole('complementary', { name: 'Chat sessions' })
    expect(within(sidebar).getAllByRole('listitem')).toHaveLength(1)
  })

  it('keeps chats after signing out, and shows each customer only their own', async () => {
    const user = userEvent.setup()
    apiMock()
    render(<App />)
    await signIn(user)
    await ask(user, 'avery question')
    await screen.findByText('You have three accounts.')

    await user.click(screen.getByRole('button', { name: 'Sign out' }))
    expect(screen.getByRole('button', { name: 'Sign in' })).toBeInTheDocument()
    expect(sessionStorage.getItem('bank-demo.auth')).toBeNull()

    mockFetch(() => jsonResponse({ ...LOGIN_OK, customer_id: 'cust_002' }))
    await user.selectOptions(screen.getByLabelText('Customer'), 'jordan')
    await signIn(user)
    expect(screen.queryByText('avery question', { selector: '.session-link' })).not.toBeInTheDocument()
  })
})
