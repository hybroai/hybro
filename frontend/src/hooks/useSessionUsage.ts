'use client'

import { useQuery } from '@tanstack/react-query'
import { getSessionUsage } from '@/lib/api/session'
import { useUser } from '@/lib/auth'

/** The figures of the last 30 days, by the browser's days. Every page reads this one answer, so a figure is the same everywhere. */
export function useSessionUsage() {
  const { user, isLoaded, isSignedIn } = useUser()
  const userId = user?.id ?? ''
  const timeZone = Intl.DateTimeFormat().resolvedOptions().timeZone
  return useQuery({
    // Below the key of the sessions, so what refreshes those refreshes it too.
    queryKey: ['sessions', userId, 'usage', timeZone],
    queryFn: ({ signal }) => getSessionUsage(timeZone, undefined, signal),
    enabled: Boolean(isLoaded && isSignedIn && userId),
    staleTime: 10_000,
    refetchInterval: 60_000,
    refetchOnWindowFocus: true,
  })
}
