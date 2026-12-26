'use client'

import { useMemo } from 'react'
import { useInfiniteQuery, useQuery } from '@tanstack/react-query'
import { listSessions, type SessionListFilters, type SessionListResponse, type SessionSummary } from '@/lib/api/session'

// Sessions are opened by clients outside the app, so the list polls even when
// nothing in it is active: a new session waiting for approval must appear
// without a remount.
export const SESSIONS_POLL_MS = 15_000

// Without client ids the key is the one the sidebar badge, the Overview and
// the unfiltered table share, so they make one request.
export function sessionsQueryKey(userId: string, clientIds: readonly string[] = []) {
  return clientIds.length
    ? ['sessions', userId, { clients: [...clientIds].sort() }] as const
    : ['sessions', userId] as const
}

export function sessionsQueryOptions(userId: string, clientIds: readonly string[] = []) {
  const clients = [...clientIds].sort()
  return {
    queryKey: sessionsQueryKey(userId, clients),
    queryFn: ({ signal }: { signal: AbortSignal }) => listSessions(
      undefined,
      signal,
      clients.length ? { clientIds: clients } : undefined,
    ),
    staleTime: 10_000,
    refetchInterval: SESSIONS_POLL_MS,
    refetchOnWindowFocus: true,
  }
}

export function useSessions({ userId, enabled, clientIds }: {
  userId: string
  enabled: boolean
  /** Only these clients' sessions, asked of the server. */
  clientIds?: readonly string[]
}) {
  return useQuery<SessionListResponse>({
    ...sessionsQueryOptions(userId, clientIds),
    enabled,
    // A filter change keeps the previous rows on screen while it loads; the
    // rows of another user, or of a signed-out reader, are never kept.
    placeholderData: (previous, previousQuery) =>
      previousQuery?.queryKey[1] === userId ? previous : undefined,
  })
}

/** The sessions that fit `filters`, in pages: 100, then the next 100 older ones. */
export function useSessionList({ userId, enabled, filters }: {
  userId: string
  enabled: boolean
  filters: SessionListFilters
}) {
  const query = useInfiniteQuery({
    queryKey: ['sessions', userId, 'list', filters],
    queryFn: ({ signal, pageParam }) => listSessions(undefined, signal, { ...filters, before: pageParam }),
    initialPageParam: undefined as string | undefined,
    // A refetch reads every open page again, each from the new cursor of the one
    // before, so no session is missing after some moved to the top.
    getNextPageParam: page => page.next_cursor ?? undefined,
    enabled,
    staleTime: 10_000,
    refetchInterval: ({ state }) => SESSIONS_POLL_MS * (state.data?.pages.length ?? 1),
    refetchOnWindowFocus: true,
  })
  const pages = query.data?.pages
  // The first page also holds older sessions that wait for the owner; they come
  // again on their own page.
  const sessions = useMemo(() => {
    const byId = new Map<string, SessionSummary>()
    for (const session of pages?.flatMap(page => page.sessions) ?? []) {
      if (!byId.has(session.session_id)) byId.set(session.session_id, session)
    }
    return [...byId.values()]
  }, [pages])
  return { ...query, sessions, total: pages?.at(-1)?.total ?? 0 }
}

export function waitingOnOwnerCount(sessions: readonly SessionSummary[] | undefined): number {
  return sessions?.filter(session => session.state === 'waiting_on_owner').length ?? 0
}
