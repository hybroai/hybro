'use client'

import { useQuery } from '@tanstack/react-query'
import { listSessions, type SessionListResponse, type SessionSummary } from '@/lib/api/session'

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

export function waitingOnOwnerCount(sessions: readonly SessionSummary[] | undefined): number {
  return sessions?.filter(session => session.state === 'waiting_on_owner').length ?? 0
}
