import { describe, expect, it, vi } from 'vitest'

// The same-origin setup: an empty api_base_url gives relative API paths, which
// `new URL()` cannot parse.
const calls = vi.hoisted(() => ({ urls: [] as string[] }))
vi.mock('@/lib/utils', () => ({ getApiUrl: (endpoint: string) => `/api/v1/${endpoint}` }))
vi.mock('@/lib/api-client', () => ({
  apiGet: vi.fn(async (url: string) => {
    calls.urls.push(url)
    return {}
  }),
  apiPost: vi.fn(),
}))

import { getSessionSteps, getSessionUsage, listSessions } from '@/lib/api/session'

describe('session api on a relative base', () => {
  it('appends the list query to the relative path', async () => {
    await listSessions(undefined, undefined, { clientIds: ['client_a', 'no_token'] })
    await listSessions()
    await listSessions(undefined, undefined, { failed: true })
    await listSessions(undefined, undefined, { failed: false })

    expect(calls.urls).toEqual(['/api/v1/sessions?client_id=client_a&client_id=no_token', '/api/v1/sessions', '/api/v1/sessions?failed=true', '/api/v1/sessions'])
  })

  it('appends the steps query to the relative path', async () => {
    calls.urls = []
    await getSessionSteps('a/b', undefined, undefined, { limit: 50 })
    await getSessionSteps('a/b', undefined, undefined, { since: 'cr-1' })
    await getSessionSteps('a/b')

    expect(calls.urls).toEqual([
      '/api/v1/sessions/a%2Fb/steps?limit=50',
      '/api/v1/sessions/a%2Fb/steps?since=cr-1',
      '/api/v1/sessions/a%2Fb/steps',
    ])
  })

  it('asks for the figures by the days of a zone', async () => {
    calls.urls = []
    await getSessionUsage('America/Argentina/Buenos_Aires')
    expect(calls.urls).toEqual(['/api/v1/sessions/usage?time_zone=America%2FArgentina%2FBuenos_Aires'])
  })
})
