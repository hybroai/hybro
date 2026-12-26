'use client'

import { useSessionList } from '@/hooks/useSessions'
import { useUser } from '@/lib/auth'
import { rangeStart } from '@/lib/session-list-state'

/** The sessions of the last 30 days with an agent: those its figure counts. */
export function useAgentSessions(agentId: string) {
  const { user, isLoaded, isSignedIn } = useUser()
  return useSessionList({
    userId: user?.id ?? '',
    enabled: Boolean(isLoaded && isSignedIn && user?.id),
    filters: { agentId, activeSince: new Date(rangeStart('30d')!).toISOString() },
  })
}
