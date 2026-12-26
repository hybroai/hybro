import { beforeEach, describe, expect, it, vi } from 'vitest'
import { renderHook } from '@testing-library/react'
import { rangeStart } from '@/lib/session-list-state'

const mocks = vi.hoisted(() => ({
  useSessionList: vi.fn(),
  auth: { user: { id: 'user-1' } as { id: string } | null, isLoaded: true, isSignedIn: true },
}))
vi.mock('@/hooks/useSessions', () => ({ useSessionList: mocks.useSessionList }))
vi.mock('@/lib/auth', () => ({ useUser: () => mocks.auth }))

import { useRecentSessions } from '@/hooks/useRecentSessions'

beforeEach(() => {
  mocks.useSessionList.mockReset()
  mocks.auth = { user: { id: 'user-1' }, isLoaded: true, isSignedIn: true }
})

describe('useRecentSessions', () => {
  it.each([{ agentIds: ['a', 'b'] }, { clientIds: ['client_ci'] }])('reads the last 30 days of %o', who => {
    renderHook(() => useRecentSessions(who))
    expect(mocks.useSessionList).toHaveBeenCalledWith({
      userId: 'user-1', enabled: true, filters: { ...who, activeSince: new Date(rangeStart('30d')!).toISOString() },
    })
  })

  // Without an id the route lists every session.
  it.each([{ agentIds: [] }, { clientIds: [] }])('asks nothing for %o', who => {
    renderHook(() => useRecentSessions(who))
    expect(mocks.useSessionList).toHaveBeenCalledWith(expect.objectContaining({ enabled: false }))
  })

  it('waits for the owner', () => {
    mocks.auth = { user: null, isLoaded: false, isSignedIn: false }
    renderHook(() => useRecentSessions({ agentIds: ['a'] }))
    expect(mocks.useSessionList).toHaveBeenCalledWith(expect.objectContaining({ userId: '', enabled: false }))
  })
})
