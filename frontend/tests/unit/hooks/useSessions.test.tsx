import { describe, expect, it, vi } from 'vitest'

const api = vi.hoisted(() => ({ listSessions: vi.fn(async () => ({ sessions: [], has_more: false })) }))
vi.mock('@/lib/api/session', () => ({ listSessions: api.listSessions }))

import { SESSIONS_POLL_MS, sessionsQueryKey, sessionsQueryOptions, waitingOnOwnerCount } from '@/hooks/useSessions'
import type { SessionSummary } from '@/lib/api/session'

const summary = (id: string, state: SessionSummary['state']): SessionSummary => ({
  session_id: id,
  client_label: 'Client',
  client: { client_id: 'no_token', name: 'No token', has_token: false },
  agents: [],
  state,
  paused_agent_id: null,
  conversation_id: `conv-${id}`,
  opened_at: '2026-10-14T00:00:00Z',
  last_activity_at: '2026-10-14T00:00:00Z',
  closed_at: null,
})

describe('useSessions', () => {
  it('keys the query by user and polls unconditionally', () => {
    const options = sessionsQueryOptions('user-1')
    expect(sessionsQueryKey('user-1')).toEqual(['sessions', 'user-1'])
    expect(options.queryKey).toEqual(['sessions', 'user-1'])
    expect(options.staleTime).toBe(10_000)
    // Sessions are created outside the app, so polling never stops.
    expect(SESSIONS_POLL_MS).toBe(15_000)
    expect(options.refetchInterval).toBe(15_000)
  })

  it('sends no client filter without ids, so every list reader shares one request', async () => {
    const signal = new AbortController().signal
    const options = sessionsQueryOptions('user-1', [])
    expect(options.queryKey).toEqual(['sessions', 'user-1'])
    await options.queryFn({ signal })
    expect(api.listSessions).toHaveBeenLastCalledWith(undefined, signal, undefined)
  })

  it('keys and sends a client filter by its sorted ids', async () => {
    const signal = new AbortController().signal
    const options = sessionsQueryOptions('user-1', ['no_token', 'client_b', 'client_a'])
    expect(sessionsQueryKey('user-1', ['client_b', 'client_a'])).toEqual(['sessions', 'user-1', { clients: ['client_a', 'client_b'] }])
    expect(options.queryKey).toEqual(['sessions', 'user-1', { clients: ['client_a', 'client_b', 'no_token'] }])
    await options.queryFn({ signal })
    expect(api.listSessions).toHaveBeenLastCalledWith(undefined, signal, { clientIds: ['client_a', 'client_b', 'no_token'] })
  })

  it('counts sessions waiting on the owner', () => {
    expect(waitingOnOwnerCount([
      summary('a', 'waiting_on_owner'),
      summary('b', 'working'),
      summary('c', 'waiting_on_owner'),
      summary('d', 'closed'),
    ])).toBe(2)
    expect(waitingOnOwnerCount(undefined)).toBe(0)
  })
})
