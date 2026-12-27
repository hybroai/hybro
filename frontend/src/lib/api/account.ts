// The owner account API (backend `api_gateway/routes/auth_routes.py`).
// Sign-in and setup answer with the page's half of the sign-in; the other half is
// an HttpOnly cookie, which no code reads (see `lib/browser-token.ts`).
import { getApiUrl } from '../utils'
import { ApiError, apiClient } from '../api-client'
import { BrowserStorageRefused, clearBrowserToken, saveBrowserToken } from '../browser-token'

export interface OwnerProfile {
  user_id: string
  name: string
  email: string
}

export interface AuthStatus {
  account_exists: boolean
  /** Set only when this browser is signed in as the owner. */
  owner: OwnerProfile | null
}

interface SignedInResponse extends OwnerProfile {
  browser_token: string
}

export interface BrowserSession {
  id: string
  created_at: string
  last_used_at: string
  user_agent: string
  current: boolean
}

export interface SetupInput {
  code: string
  name: string
  email: string
  password: string
}

const url = (path: string) => getApiUrl(`auth/${path}`)

export function getAuthStatus(signal?: AbortSignal): Promise<AuthStatus> {
  return apiClient<AuthStatus>(url('status'), { signal })
}

/** Creates the owner and signs this browser in. */
export async function setupOwner(input: SetupInput): Promise<void> {
  const signedIn = await apiClient<SignedInResponse>(url('setup'), { method: 'POST', body: input })
  saveBrowserToken(signedIn.browser_token)
}

export async function signIn(email: string, password: string): Promise<void> {
  const signedIn = await apiClient<SignedInResponse>(url('sign-in'), { method: 'POST', body: { email, password } })
  saveBrowserToken(signedIn.browser_token)
}

/** The request needs the token to end the session, so it is forgotten after it. */
export async function signOut(): Promise<void> {
  try {
    await apiClient<void>(url('sign-out'), { method: 'POST', body: {} })
  } finally {
    clearBrowserToken()
  }
}

export function updateProfile(update: { name: string; email: string }): Promise<OwnerProfile> {
  return apiClient<OwnerProfile>(url('profile'), { method: 'PATCH', body: update })
}

/** Changes the password; the backend signs out every other browser. */
export function changePassword(change: { current_password: string; new_password: string }): Promise<void> {
  return apiClient<void>(url('password'), { method: 'POST', body: change })
}

export function listBrowsers(): Promise<{ items: BrowserSession[] }> {
  return apiClient<{ items: BrowserSession[] }>(url('browsers'))
}

export function revokeBrowser(browserId: string): Promise<void> {
  return apiClient<void>(url(`browsers/${encodeURIComponent(browserId)}`), { method: 'DELETE' })
}

function refusal(error: unknown): { code?: unknown; message?: unknown } {
  const detail = error instanceof ApiError ? (error.details as { detail?: unknown } | null | undefined)?.detail : null
  return typeof detail === 'object' && detail !== null ? detail : {}
}

/** The message for a refused account request, from the backend or the browser, else `fallback`. */
export function accountErrorMessage(error: unknown, fallback: string): string {
  if (error instanceof BrowserStorageRefused) return error.message
  const { message } = refusal(error)
  return typeof message === 'string' && message ? message : fallback
}

/** The backend's name for a refusal, such as `invalid_credentials`. */
export function accountErrorCode(error: unknown): unknown {
  return refusal(error).code
}
