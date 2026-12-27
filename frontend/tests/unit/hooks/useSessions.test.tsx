import type { ReactNode } from 'react'
import { QueryClient, QueryClientProvider } from '@tanstack/react-query'
import { act, renderHook, waitFor } from '@testing-library/react'
import { describe, expect, it, vi } from 'vitest'

const api = vi.hoisted(() => ({
  listSessions: vi.fn(async (): Promise<import('@/lib/api/session').SessionListResponse> => ({ sessions: [], has_more: false, total: 0, next_cursor: null })),
}))
vi.mock('@/lib/api/session', () => ({ listSessions: api.listSessions }))

import { SESSIONS_POLL_MS, sessionsQueryKey, sessionsQueryOptions, useSessionList, waitingOnOwnerCount } from '@/hooks/useSessions'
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
    const { hook } = setUp({ agentIds: ['agent-1'] })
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
    expect(api.listSessions).toHaveBeenLastCalledWith(undefined, expect.anything(), { agentIds: ['agent-1'], before: 'after-a' })
  })

  it('finds a session that moved to the top between the first page and "Show more"', async () => {
    const { hook } = setUp()
    let order = ['a', 'b', 'c', 'd']
    // As the backend: the sessions that are older than the cursor's.
    api.listSessions.mockImplementation(async (...args: unknown[]) => {
      const before = (args[2] as ListOptions).before
      const from = before ? order.indexOf(before) + 1 : 0
      return page(order.slice(from, from + 2), from + 2 < order.length ? order[from + 1] : null, 4)
    })
    const { result } = hook()
    await waitFor(() => expect(ids(result.current.sessions)).toEqual(['a', 'b']))
    order = ['d', 'a', 'b', 'c']
    await act(async () => { await result.current.showMore() })
    await waitFor(() => expect(ids(result.current.sessions)).toEqual(['d', 'a', 'b', 'c']))
  })

  it('keeps the error of an older page, which another read would clear', async () => {
    const { hook } = setUp()
    api.listSessions.mockResolvedValueOnce(page(['a'], 'after-a')).mockRejectedValueOnce(new Error('down')).mockResolvedValue(page(['a'], 'after-a'))
    const { result } = hook()
    await waitFor(() => expect(result.current.sessions).toHaveLength(1))
    await act(async () => { await result.current.showMore() })
    await waitFor(() => expect(result.current.isFetchNextPageError).toBe(true))
    expect(api.listSessions).toHaveBeenCalledTimes(2)
  })

  /** Each read waits for its answer, in the order they were asked for. */
  const heldReads = () => {
    const reads: { resolve: (page: SessionListResponse) => void; reject: (error: Error) => void }[] = []
    api.listSessions.mockImplementation(() => new Promise((resolve, reject) => { reads.push({ resolve, reject }) }))
    const settle = async (index: number, answer: SessionListResponse | Error) => {
      await waitFor(() => expect(reads.length).toBeGreaterThan(index))
      await act(async () => { if (answer instanceof Error) reads[index].reject(answer); else reads[index].resolve(answer) })
    }
    return { reads, settle }
  }

  it.each([['ends', page(['a'], 'after-a')], ['fails', new Error('down')]])('is showing more until the read after the older page %s', async (_, last) => {
    const { hook } = setUp()
    const { reads, settle } = heldReads()
    const { result } = hook()
    await settle(0, page(['a'], 'after-a'))
    await waitFor(() => expect(result.current.sessions).toHaveLength(1))
    expect(result.current.isShowingMore).toBe(false)

    act(() => { void result.current.showMore() })
    expect(result.current.isShowingMore).toBe(true)
    await settle(1, page(['b'], 'after-b'))
    await waitFor(() => expect(reads).toHaveLength(3))
    expect(result.current.isFetchingNextPage).toBe(false)
    expect(result.current.isShowingMore).toBe(true)
    await settle(2, last)
    if (!(last instanceof Error)) {
      expect(result.current.isShowingMore).toBe(true)
      await settle(3, page(['b'], 'after-b'))
    }
    await waitFor(() => expect(result.current.isShowingMore).toBe(false))
  })

  it('is no longer showing more when the older page fails, and never is for a poll', async () => {
    const { hook } = setUp()
    const { settle } = heldReads()
    const { result } = hook()
    await settle(0, page(['a'], 'after-a'))
    await waitFor(() => expect(result.current.sessions).toHaveLength(1))
    act(() => { void result.current.showMore() })
    await settle(1, new Error('down'))
    await waitFor(() => expect(result.current.isFetchNextPageError).toBe(true))
    expect(result.current.isShowingMore).toBe(false)

    act(() => { void result.current.refetch() })
    await waitFor(() => expect(result.current.isFetching).toBe(true))
    expect(result.current.isShowingMore).toBe(false)
    await settle(2, page(['a'], 'after-a'))
  })

  it.each([
    // The rest of `showMore` then reads the new filter's list again.
    ['the older page', false],
    // Nothing is left to do: leaving a list ends its reads.
    ['the read after it', true],
  ])('is free again after a change of filter during %s', async (_, second) => {
    const { client, hook } = setUp({ agentIds: ['one'] })
    const { reads, settle } = heldReads()
    client.setQueryData(['sessions', 'user-1', 'list', { agentIds: ['two'] }], { pages: [page(['c'], 'after-c')], pageParams: [undefined] })
    const { result, rerender } = hook()
    await settle(0, page(['a'], 'after-a'))
    await waitFor(() => expect(result.current.sessions).toHaveLength(1))
    act(() => { void result.current.showMore() })
    if (second) await settle(1, page(['b'], 'after-b'))
    await waitFor(() => expect(reads).toHaveLength(second ? 3 : 2))

    rerender({ agentIds: ['two'] })
    expect(ids(result.current.sessions)).toEqual(['c'])
    if (!second) {
      await waitFor(() => expect(reads).toHaveLength(3))
      expect(result.current.isShowingMore).toBe(true)
      await settle(2, page(['c'], 'after-c'))
    }
    await waitFor(() => expect(result.current.isShowingMore).toBe(false))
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
    const { client, hook } = setUp({ agentIds: ['agent-1'] })
    api.listSessions.mockResolvedValue(page(['a'], null))
    const { result } = hook()
    await waitFor(() => expect(result.current.sessions).toHaveLength(1))
    expect(client.getQueryCache().getAll().map(query => query.queryKey)).toEqual([['sessions', 'user-1', 'list', { agentIds: ['agent-1'] }]])
    await act(async () => { await client.invalidateQueries({ queryKey: ['sessions'] }) })
    expect(api.listSessions).toHaveBeenCalledTimes(2)
  })
})
