import type { ReactNode } from 'react'
import { QueryClient, QueryClientProvider } from '@tanstack/react-query'
import { renderHook, waitFor } from '@testing-library/react'
import { expect, it, vi } from 'vitest'

const api = vi.hoisted(() => ({ getSessionUsage: vi.fn(async () => ({ sessions: 3 })) }))
vi.mock('@/lib/api/session', () => api)
const auth = vi.hoisted(() => ({ isSignedIn: true }))
vi.mock('@/lib/auth', () => ({ useUser: () => ({ user: auth.isSignedIn ? { id: 'u' } : null, isLoaded: true, isSignedIn: auth.isSignedIn }) }))

import { useSessionUsage } from '@/hooks/useSessionUsage'

const zone = Intl.DateTimeFormat().resolvedOptions().timeZone

function setUp() {
  const client = new QueryClient()
  const wrapper = ({ children }: { children: ReactNode }) => <QueryClientProvider client={client}>{children}</QueryClientProvider>
  return { client, ...renderHook(() => useSessionUsage(), { wrapper }) }
}

it('reads the figures by the days of the browser, under the key of the sessions, every minute and on focus', async () => {
  const { client, result } = setUp()
  await waitFor(() => expect(result.current.data).toEqual({ sessions: 3 }))
  expect(api.getSessionUsage).toHaveBeenCalledWith(zone, undefined, expect.any(AbortSignal))
  const query = client.getQueryCache().find({ queryKey: ['sessions', 'u', 'usage', zone] })!
  expect(query.observers[0].options).toMatchObject({ refetchInterval: 60_000, refetchOnWindowFocus: true })

  // A deleted or answered session refreshes it with the lists.
  await client.invalidateQueries({ queryKey: ['sessions'] })
  expect(api.getSessionUsage).toHaveBeenCalledTimes(2)
})

it('reads nothing while nobody is signed in', () => {
  auth.isSignedIn = false
  api.getSessionUsage.mockClear()
  setUp()
  expect(api.getSessionUsage).not.toHaveBeenCalled()
})
