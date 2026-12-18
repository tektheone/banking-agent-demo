// Thin client for the API behind the edge gateway. Every path is same-origin (/api/...), so the browser
// never talks to the backend directly.

export interface ToolCall {
  tool: string
  arguments: Record<string, unknown>
  ok: boolean
}

export interface AgentCall {
  agent: string
  request: string
  ok: boolean
  tools: ToolCall[]
}

export interface ChatResponse {
  session_id: string
  answer: string
  agents: AgentCall[]
}

export interface LoginResponse {
  access_token: string
  token_type: string
  expires_in: number
  customer_id: string
}

export type ApiErrorKind = 'unauthorized' | 'rate_limited' | 'blocked' | 'unavailable' | 'network' | 'other'

export class ApiError extends Error {
  readonly kind: ApiErrorKind
  readonly status: number | null

  constructor(kind: ApiErrorKind, message: string, status: number | null = null) {
    super(message)
    this.name = 'ApiError'
    this.kind = kind
    this.status = status
  }
}

/** FastAPI errors look like {"detail": "..."} (or a list for 422); the WAF and gateway answer with HTML or text. */
async function detailOf(response: Response): Promise<string | null> {
  try {
    const body: unknown = await response.json()
    if (body && typeof body === 'object' && 'detail' in body && typeof body.detail === 'string') {
      return body.detail
    }
  } catch {
    // Not JSON: the message came from the gateway or the WAF, not from the backend.
  }
  return null
}

async function toApiError(response: Response, context: 'login' | 'chat'): Promise<ApiError> {
  const detail = await detailOf(response)
  const status = response.status
  if (status === 401) {
    const message = context === 'login' ? (detail ?? 'Invalid username or password.') : 'Your session has expired. Sign in again.'
    return new ApiError('unauthorized', message, status)
  }
  if (status === 429) {
    return new ApiError('rate_limited', 'Too many requests. Wait a moment, then try again.', status)
  }
  if (status === 403 && detail === null) {
    return new ApiError('blocked', 'The request was blocked by the web application firewall.', status)
  }
  if (status === 413) {
    return new ApiError('other', 'That message is too large to send.', status)
  }
  if (status === 502 || status === 503 || status === 504) {
    return new ApiError('unavailable', detail ?? 'The service is temporarily unavailable. Try again shortly.', status)
  }
  return new ApiError('other', detail ?? `The request failed (HTTP ${status}).`, status)
}

async function post(path: string, body: unknown, token: string | null, context: 'login' | 'chat'): Promise<unknown> {
  let response: Response
  try {
    response = await fetch(path, {
      method: 'POST',
      headers: {
        'Content-Type': 'application/json',
        ...(token ? { Authorization: `Bearer ${token}` } : {}),
      },
      body: JSON.stringify(body),
    })
  } catch {
    throw new ApiError('network', 'Cannot reach the server. Check that the stack is running and try again.')
  }
  if (!response.ok) {
    throw await toApiError(response, context)
  }
  return response.json()
}

export async function login(username: string, password: string): Promise<LoginResponse> {
  return (await post('/api/auth/login', { username, password }, null, 'login')) as LoginResponse
}

export async function sendChat(token: string, sessionId: string, message: string): Promise<ChatResponse> {
  return (await post('/api/chat', { session_id: sessionId, message }, token, 'chat')) as ChatResponse
}
