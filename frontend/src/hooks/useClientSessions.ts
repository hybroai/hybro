'use client'

import { useSessionList } from '@/hooks/useSessions'
import { useUser } from '@/lib/auth'
import { rangeStart } from '@/lib/session-list-state'

/** The sessions of the last 30 days of a client: those its figure counts. */
export function useClientSessions(clientId: string) {
  const { user, isLoaded, isSignedIn } = useUser()
  return useSessionList({
    userId: user?.id ?? '',
    enabled: Boolean(isLoaded && isSignedIn && user?.id),
    filters: { clientIds: [clientId], activeSince: new Date(rangeStart('30d')!).toISOString() },
  })
}
