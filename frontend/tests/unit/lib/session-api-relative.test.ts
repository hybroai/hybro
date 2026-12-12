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

import { listSessions } from '@/lib/api/session'

describe('session api on a relative base', () => {
  it('appends the list query to the relative path', async () => {
    await listSessions(undefined, undefined, { clientIds: ['client_a', 'no_token'] })
    await listSessions()

    expect(calls.urls).toEqual(['/api/v1/sessions?client_id=client_a&client_id=no_token', '/api/v1/sessions'])
  })
})
