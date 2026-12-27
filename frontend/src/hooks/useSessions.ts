'use client'

import { useMemo, useState } from 'react'
import { useInfiniteQuery, useQuery } from '@tanstack/react-query'
import { listSessions, type SessionListFilters, type SessionListResponse, type SessionSummary } from '@/lib/api/session'

// Sessions are opened by clients outside the app, so the list polls even when
// nothing in it is active: a new session waiting for approval must appear
// without a remount.
export const SESSIONS_POLL_MS = 15_000

// Notifications and the Overview share it, so they make one request.
export function sessionsQueryKey(userId: string) {
  return ['sessions', userId] as const
}

export function sessionsQueryOptions(userId: string) {
  return {
    queryKey: sessionsQueryKey(userId),
    queryFn: ({ signal }: { signal: AbortSignal }) => listSessions(undefined, signal),
    staleTime: 10_000,
    refetchInterval: SESSIONS_POLL_MS,
    refetchOnWindowFocus: true,
  }
}

export function useSessions({ userId, enabled }: { userId: string; enabled: boolean }) {
  return useQuery<SessionListResponse>({ ...sessionsQueryOptions(userId), enabled })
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
    // before, so a session that moved to the top is there.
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
  // `isFetchingNextPage` ends before the second read of `showMore`.
  const [isShowingMore, setShowingMore] = useState(false)
  const showMore = async () => {
    setShowingMore(true)
    // The page starts where the last read of the one before ended. A session that
    // moved to the top since is in neither, so all are read again.
    const { isFetchNextPageError } = await query.fetchNextPage()
    if (!isFetchNextPageError) await query.refetch()
    setShowingMore(false)
  }
  return { ...query, sessions, total: pages?.at(-1)?.total ?? 0, showMore, isShowingMore }
}

export type SessionList = ReturnType<typeof useSessionList>

export function waitingOnOwnerCount(sessions: readonly SessionSummary[] | undefined): number {
  return sessions?.filter(session => session.state === 'waiting_on_owner').length ?? 0
}
