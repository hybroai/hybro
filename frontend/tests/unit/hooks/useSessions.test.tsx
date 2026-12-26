import type { ReactNode } from 'react'
import { QueryClient, QueryClientProvider } from '@tanstack/react-query'
import { act, renderHook, waitFor } from '@testing-library/react'
import { describe, expect, it, vi } from 'vitest'

const api = vi.hoisted(() => ({
  listSessions: vi.fn(async (): Promise<import('@/lib/api/session').SessionListResponse> => ({ sessions: [], has_more: false, total: 0, next_cursor: null })),
}))
vi.mock('@/lib/api/session', () => ({ listSessions: api.listSessions }))

import { SESSIONS_POLL_MS, sessionsQueryKey, sessionsQueryOptions, useSessionList, useSessions, waitingOnOwnerCount } from '@/hooks/useSessions'
import type { SessionListFilters, SessionListResponse, SessionSummary } from '@/lib/api/session'

const summary = (id: string, state: SessionSummary['state']): SessionSummary => ({
  session_id: id,
  client_label: 'Client',
  client: { client_id: 'no_token', name: 'No token', has_token: false },
  agents: [],
  state,
  reason: null,
  paused_agent_id: null,
  conversation_id: `conv-${id}`,
  opened_at: '2026-10-14T00:00:00Z',
  last_activity_at: '2026-10-14T00:00:00Z',
  closed_at: null,
  total_steps: 0,
  steps: [],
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

  it('keeps the rows on a filter change but never across users', async () => {
    const client = new QueryClient({ defaultOptions: { queries: { retry: false } } })
    const wrapper = ({ children }: { children: ReactNode }) => (
      <QueryClientProvider client={client}>{children}</QueryClientProvider>
    )
    const rows = { sessions: [summary('a', 'working')], has_more: false, total: 1, next_cursor: null }
    api.listSessions.mockResolvedValueOnce(rows)
    const pending = new Promise<never>(() => {})
    const { result, rerender } = renderHook(
      (props: Parameters<typeof useSessions>[0]) => useSessions(props),
      { wrapper, initialProps: { userId: 'user-1', enabled: true } as Parameters<typeof useSessions>[0] },
    )
    await waitFor(() => expect(result.current.data).toEqual(rows))

    api.listSessions.mockReturnValueOnce(pending)
    rerender({ userId: 'user-1', enabled: true, clientIds: ['client_a'] })
    expect(result.current.isPlaceholderData).toBe(true)
    expect(result.current.data).toEqual(rows)

    api.listSessions.mockReturnValueOnce(pending)
    rerender({ userId: 'user-2', enabled: true })
    expect(result.current.isPlaceholderData).toBe(false)
    expect(result.current.data).toBeUndefined()

    rerender({ userId: '', enabled: false })
    expect(result.current.data).toBeUndefined()
    client.clear()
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

type ListOptions = SessionListFilters & { before?: string }

describe('useSessionList', () => {
  const page = (ids: string[], next: string | null, total = 150): SessionListResponse => ({
    sessions: ids.map(id => summary(id, 'completed')), has_more: next !== null, total, next_cursor: next,
  })
  const setUp = (filters: SessionListFilters = {}) => {
    api.listSessions.mockReset()
    const client = new QueryClient({ defaultOptions: { queries: { retry: false } } })
    const wrapper = ({ children }: { children: ReactNode }) => <QueryClientProvider client={client}>{children}</QueryClientProvider>
    const hook = () => renderHook(
      (props: SessionListFilters) => useSessionList({ userId: 'user-1', enabled: true, filters: props }),
      { wrapper, initialProps: filters },
    )
    return { client, hook }
  }
  const ids = (list: SessionSummary[]) => list.map(item => item.session_id)
  const cursors = () => (api.listSessions.mock.calls as unknown as [unknown, unknown, ListOptions][]).map(call => call[2].before)

  it('reads older pages, and a poll reads both again, the second from the new cursor', async () => {
    const { hook } = setUp({ agentId: 'agent-1' })
    api.listSessions.mockResolvedValueOnce(page(['a', 'b'], 'after-b')).mockResolvedValueOnce(page(['c', 'd'], null))
    const { result } = hook()
    await waitFor(() => expect(ids(result.current.sessions)).toEqual(['a', 'b']))
    expect(result.current.total).toBe(150)
    await act(async () => { await result.current.fetchNextPage() })
    await waitFor(() => expect(ids(result.current.sessions)).toEqual(['a', 'b', 'c', 'd']))
    expect(result.current.hasNextPage).toBe(false)

    // `d` became the newest: `b` slid to the second page.
    api.listSessions.mockResolvedValueOnce(page(['d', 'a'], 'after-a', 151)).mockResolvedValueOnce(page(['b', 'c'], null, 151))
    await act(async () => { await result.current.refetch() })
    await waitFor(() => expect(ids(result.current.sessions)).toEqual(['d', 'a', 'b', 'c']))
    expect(result.current.total).toBe(151)
    expect(cursors()).toEqual([undefined, 'after-b', undefined, 'after-a'])
    expect(api.listSessions).toHaveBeenLastCalledWith(undefined, expect.anything(), { agentId: 'agent-1', before: 'after-a' })
  })

  it('polls every 15 seconds for each open page', async () => {
    vi.useFakeTimers({ shouldAdvanceTime: true })
    try {
      const { hook } = setUp()
      api.listSessions.mockImplementation(async (...args: unknown[]) => (args[2] as ListOptions).before ? page(['b'], null) : page(['a'], 'after-a'))
      const { result, unmount } = hook()
      await waitFor(() => expect(result.current.sessions).toHaveLength(1))
      await act(async () => { await result.current.fetchNextPage() })
      await waitFor(() => expect(result.current.sessions).toHaveLength(2))
      expect(api.listSessions).toHaveBeenCalledTimes(2)
      await act(async () => { await vi.advanceTimersByTimeAsync(20_000) })
      expect(api.listSessions).toHaveBeenCalledTimes(2)
      await act(async () => { await vi.advanceTimersByTimeAsync(11_000) })
      expect(api.listSessions).toHaveBeenCalledTimes(4)
      unmount()
    } finally {
      vi.useRealTimers()
    }
  })

  it('shows a session that is on two pages once, as the first page has it', async () => {
    const { hook } = setUp()
    api.listSessions
      .mockResolvedValueOnce({ ...page(['held', 'a'], 'after-a'), sessions: [summary('held', 'waiting_on_owner'), summary('a', 'completed')] })
      .mockResolvedValueOnce(page(['b', 'held'], null))
    const { result } = hook()
    await waitFor(() => expect(result.current.sessions).toHaveLength(2))
    await act(async () => { await result.current.fetchNextPage() })
    await waitFor(() => expect(ids(result.current.sessions)).toEqual(['held', 'a', 'b']))
    expect(result.current.sessions[0].state).toBe('waiting_on_owner')
  })

  it('keeps the rows when an older page or a poll fails', async () => {
    const { hook } = setUp()
    api.listSessions.mockResolvedValueOnce(page(['a'], 'after-a')).mockRejectedValueOnce(new Error('down'))
    const { result } = hook()
    await waitFor(() => expect(ids(result.current.sessions)).toEqual(['a']))
    await act(async () => { await result.current.fetchNextPage() })
    await waitFor(() => expect(result.current.isFetchNextPageError).toBe(true))
    expect(ids(result.current.sessions)).toEqual(['a'])
    expect(result.current.hasNextPage).toBe(true)

    api.listSessions.mockRejectedValueOnce(new Error('down'))
    await act(async () => { await result.current.refetch() })
    await waitFor(() => expect(result.current.isRefetchError).toBe(true))
    expect(ids(result.current.sessions)).toEqual(['a'])
  })

  it('shows none of the old rows while a new filter loads', async () => {
    const { hook } = setUp()
    api.listSessions.mockResolvedValueOnce(page(['a'], null))
    const { result, rerender } = hook()
    await waitFor(() => expect(ids(result.current.sessions)).toEqual(['a']))
    api.listSessions.mockReturnValueOnce(new Promise<never>(() => {}))
    rerender({ ruleId: 'rule-1' })
    expect(result.current.sessions).toEqual([])
    expect(result.current.isPending).toBe(true)
  })

  it('keeps a key of its own under the sessions every write refreshes', async () => {
    const { client, hook } = setUp({ agentId: 'agent-1' })
    api.listSessions.mockResolvedValue(page(['a'], null))
    const { result } = hook()
    await waitFor(() => expect(result.current.sessions).toHaveLength(1))
    expect(client.getQueryCache().getAll().map(query => query.queryKey)).toEqual([['sessions', 'user-1', 'list', { agentId: 'agent-1' }]])
    await act(async () => { await client.invalidateQueries({ queryKey: ['sessions'] }) })
    expect(api.listSessions).toHaveBeenCalledTimes(2)
  })
})
