'use client'

import { useQuery } from '@tanstack/react-query'
import { useMcpStatus } from '@/hooks/useMcpStatus'
import { getAuthStatus } from '@/lib/api/account'
import { publicConfig } from '@/lib/config'

export type ServiceState = 'ready' | 'not_ready' | 'checking' | 'restarting'

const CHECK_LIMIT_MS = 6000

/** Any JSON is the backend's own answer, also one that reports a problem. The proxy in front of it answers with a page. */
async function askBackend(signal: AbortSignal): Promise<void> {
  const response = await fetch(`${publicConfig().api_base_url}/health`, { cache: 'no-store', signal })
  await response.json()
}

/** Asked when the page opens, when the window gets the focus, and when `enabled` comes back. */
function useCheck(name: string, ask: (signal: AbortSignal) => Promise<unknown>, enabled: boolean): ServiceState {
  const { status } = useQuery({
    queryKey: ['service-checks', name],
    queryFn: async () => {
      await ask(AbortSignal.timeout(CHECK_LIMIT_MS))
      return true
    },
    enabled,
    retry: false,
    staleTime: 0,
    gcTime: 0,
    refetchOnWindowFocus: true,
  })
  return status === 'success' ? 'ready' : status === 'error' ? 'not_ready' : 'checking'
}

/** Whether each part of Hybro answers. After a restart all are asked again. */
export function useServiceChecks(restarting: boolean): { backend: ServiceState; mcp: ServiceState; database: ServiceState } {
  const backend = useCheck('backend', askBackend, !restarting)
  // It reads the owner from the database, and needs no sign-in, which would read the database first.
  const database = useCheck('database', getAuthStatus, !restarting)
  const mcp = useMcpStatus(!restarting).status

  return {
    backend: restarting ? 'restarting' : backend,
    mcp: restarting ? 'restarting' : mcp === 'ready' || mcp === 'checking' ? mcp : 'not_ready',
    database,
  }
}
