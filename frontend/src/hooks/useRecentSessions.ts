'use client'

import { useSessionList } from '@/hooks/useSessions'
import { useUser } from '@/lib/auth'
import { rangeStart } from '@/lib/session-list-state'

/** The sessions of the last 30 days with any of these agents, or of these clients: those the figures count. */
export function useRecentSessions(who: { agentIds: readonly string[] } | { clientIds: readonly string[] }) {
  const { user, isLoaded, isSignedIn } = useUser()
  // Without an id the route lists every session.
  const some = ('agentIds' in who ? who.agentIds : who.clientIds).length > 0
  return useSessionList({
    userId: user?.id ?? '',
    enabled: Boolean(isLoaded && isSignedIn && user?.id && some),
    filters: { ...who, activeSince: new Date(rangeStart('30d')!).toISOString() },
  })
}
