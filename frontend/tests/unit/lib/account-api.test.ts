import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
import { http, HttpResponse } from 'msw'
import { server } from '../../setup/msw-server'
import { getApiUrl } from '@/lib/utils'
import {
  accountErrorMessage,
  changePassword,
  getAuthStatus,
  listBrowsers,
  revokeBrowser,
  setupOwner,
  signIn,
  signOut,
  updateProfile,
} from '@/lib/api/account'
import { getClientAuthHeaders } from '@/lib/auth'
import { BROWSER_TOKEN_HEADER, BROWSER_TOKEN_KEY, browserTokenHeader, saveBrowserToken } from '@/lib/browser-token'
import { isPlainHttpFromAnotherMachine } from '@/lib/plain-http'

const OWNER = { user_id: 'user_local_developer', name: 'Ada', email: 'ada@example.com' }

const SIGNED_IN = { ...OWNER, browser_token: 'fixture-half' }

beforeEach(() => localStorage.clear())
afterEach(() => vi.restoreAllMocks())

describe('account API client', () => {
  it('reads the status', async () => {
    server.use(http.get(getApiUrl('auth/status'), () => HttpResponse.json({ account_exists: true, owner: OWNER })))
    await expect(getAuthStatus()).resolves.toEqual({ account_exists: true, owner: OWNER })
  })

  it('signs in with the email and password in the body', async () => {
    let body: unknown
    server.use(http.post(getApiUrl('auth/sign-in'), async ({ request }) => {
      body = await request.json()
      return HttpResponse.json(SIGNED_IN)
    }))
    await signIn('ada@example.com', 'fixture-password')
    expect(body).toEqual({ email: 'ada@example.com', password: 'fixture-password' })
  })

  it('sends the setup code with the new owner', async () => {
    let body: unknown
    server.use(http.post(getApiUrl('auth/setup'), async ({ request }) => {
      body = await request.json()
      return HttpResponse.json(SIGNED_IN)
    }))
    await setupOwner({ code: 'fixture-code', name: 'Ada', email: 'ada@example.com', password: 'fixture-password' })
    expect(body).toEqual({ code: 'fixture-code', name: 'Ada', email: 'ada@example.com', password: 'fixture-password' })
  })

  it('calls the account routes', async () => {
    const seen: string[] = []
    server.use(
      http.post(getApiUrl('auth/sign-out'), () => { seen.push('sign-out'); return new HttpResponse(null, { status: 204 }) }),
      http.patch(getApiUrl('auth/profile'), async ({ request }) => { seen.push(`profile ${JSON.stringify(await request.json())}`); return HttpResponse.json(OWNER) }),
      http.post(getApiUrl('auth/password'), async ({ request }) => { seen.push(`password ${JSON.stringify(await request.json())}`); return new HttpResponse(null, { status: 204 }) }),
      http.get(getApiUrl('auth/browsers'), () => { seen.push('browsers'); return HttpResponse.json({ items: [] }) }),
      http.delete(getApiUrl('auth/browsers/:id'), ({ params }) => { seen.push(`revoke ${params.id}`); return new HttpResponse(null, { status: 204 }) }),
    )
    await signOut()
    await updateProfile({ name: 'Ada L', email: 'ada@example.com' })
    await changePassword({ current_password: 'old-fixture', new_password: 'new-fixture' })
    await listBrowsers()
    await revokeBrowser('b-1')
    expect(seen).toEqual([
      'sign-out',
      'profile {"name":"Ada L","email":"ada@example.com"}',
      'password {"current_password":"old-fixture","new_password":"new-fixture"}',
      'browsers',
      'revoke b-1',
    ])
  })

  it('shows the backend message of a refusal, and a fallback otherwise', async () => {
    server.use(http.post(getApiUrl('auth/sign-in'), () => HttpResponse.json(
      { detail: { code: 'invalid_credentials', message: 'The email or the password is wrong.' } }, { status: 401 },
    )))
    const failure = await signIn('ada@example.com', 'wrong').catch((error: unknown) => error)
    expect(accountErrorMessage(failure, 'fallback')).toBe('The email or the password is wrong.')
    expect(accountErrorMessage(new Error('network'), 'fallback')).toBe('fallback')
  })

  it('sends no Authorization header, signed in or not', async () => {
    expect(await getClientAuthHeaders(async () => 'leftover-token')).toEqual({ 'Content-Type': 'application/json' })
    saveBrowserToken('fixture-half')
    expect(await getClientAuthHeaders(async () => 'leftover-token')).toEqual({
      'Content-Type': 'application/json',
      [BROWSER_TOKEN_HEADER]: 'fixture-half',
    })
  })
})

describe("the browser's half of the sign-in", () => {
  /** Answers sign-in and setup, and records the header of every status read. */
  function answer(token = 'fixture-half') {
    const seen: (string | null)[] = []
    const signedIn = () => HttpResponse.json({ ...OWNER, browser_token: token })
    server.use(
      http.post(getApiUrl('auth/sign-in'), signedIn),
      http.post(getApiUrl('auth/setup'), signedIn),
      http.get(getApiUrl('auth/status'), ({ request }) => {
        seen.push(request.headers.get(BROWSER_TOKEN_HEADER))
        return HttpResponse.json({ account_exists: true, owner: OWNER })
      }),
    )
    return seen
  }

  it.each([
    ['sign-in', () => signIn('ada@example.com', 'fixture-password')],
    ['setup', () => setupOwner({ code: 'c', name: 'Ada', email: 'ada@example.com', password: 'fixture-password' })],
  ])('is kept after %s and sent with the next request', async (_name, start) => {
    const seen = answer()
    await getAuthStatus()
    await start()
    await getAuthStatus()
    expect(seen).toEqual([null, 'fixture-half'])
  })

  it('is read for each request, so a sign-in in another tab counts at once', async () => {
    const seen = answer()
    await signIn('ada@example.com', 'fixture-password')
    await getAuthStatus()
    // Another tab of the same origin writes the same storage.
    localStorage.setItem(BROWSER_TOKEN_KEY, 'newer-half')
    await getAuthStatus()
    expect(seen).toEqual(['fixture-half', 'newer-half'])
  })

  it.each([
    ['accepted', () => new HttpResponse(null, { status: 204 })],
    ['refused', () => HttpResponse.json({}, { status: 503 })],
    ['lost', () => HttpResponse.error()],
  ])('goes with the sign-out and is forgotten after it, also when it is %s', async (_name, respond) => {
    saveBrowserToken('fixture-half')
    let sent: string | null = null
    server.use(http.post(getApiUrl('auth/sign-out'), ({ request }) => {
      sent = request.headers.get(BROWSER_TOKEN_HEADER)
      return respond()
    }))
    await signOut().catch(() => undefined)
    expect(sent).toBe('fixture-half')
    expect(browserTokenHeader()).toEqual({})
  })

  it('says so when the browser refuses to store it', async () => {
    answer()
    vi.spyOn(Object.getPrototypeOf(localStorage) === Object.prototype ? localStorage : Storage.prototype, 'setItem')
      .mockImplementation(() => { throw new DOMException('denied', 'SecurityError') })
    const failure = await signIn('ada@example.com', 'fixture-password').catch((error: unknown) => error)
    expect(accountErrorMessage(failure, 'fallback')).toMatch(/did not let Hybro save the sign-in/)
  })

  it('sends nothing when storage cannot be read', () => {
    vi.spyOn(Object.getPrototypeOf(localStorage) === Object.prototype ? localStorage : Storage.prototype, 'getItem')
      .mockImplementation(() => { throw new DOMException('denied', 'SecurityError') })
    expect(browserTokenHeader()).toEqual({})
  })
})

describe('plain HTTP warning', () => {
  it('warns only on plain HTTP from a host that is not this machine', () => {
    expect(isPlainHttpFromAnotherMachine({ protocol: 'http:', hostname: 'hybro.lan' })).toBe(true)
    expect(isPlainHttpFromAnotherMachine({ protocol: 'http:', hostname: '192.168.1.5' })).toBe(true)
    expect(isPlainHttpFromAnotherMachine({ protocol: 'https:', hostname: 'hybro.example' })).toBe(false)
    for (const hostname of ['localhost', '127.0.0.1', '[::1]', 'app.localhost', '127.0.0.2']) {
      expect(isPlainHttpFromAnotherMachine({ protocol: 'http:', hostname })).toBe(false)
    }
  })
})
