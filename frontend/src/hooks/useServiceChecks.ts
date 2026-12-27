'use client'

import { useQuery } from '@tanstack/react-query'
import { getAuthStatus } from '@/lib/api/account'
import { publicConfig } from '@/lib/config'
import { parseMcpStatus } from '@/lib/mcp'

export type ServiceState = 'ready' | 'not_ready' | 'checking' | 'restarting'

const CHECK_LIMIT_MS = 6000

/** Any JSON is the backend's own answer, also one that reports a problem. The proxy in front of it answers with a page. */
async function askBackend(signal: AbortSignal): Promise<void> {
  const response = await fetch(`${publicConfig().api_base_url}/health`, { cache: 'no-store', signal })
  await response.json()
}

/** The web server asks MCP and says how it is. */
async function askMcp(signal: AbortSignal): Promise<void> {
  const response = await fetch('/hybro-mcp', { cache: 'no-store', signal })
  if (!response.ok || parseMcpStatus(await response.json()) !== 'ready') throw new Error('MCP is not ready')
}

/** Asked when the page opens, when the window gets the focus, and when `enabled` comes back. */
function useCheck(key: unknown[], ask: (signal: AbortSignal) => Promise<unknown>, enabled: boolean): ServiceState {
  const { status } = useQuery({
    queryKey: ['service-checks', ...key],
    queryFn: async ({ signal }) => {
      // Ends at the limit or when the page closes. Not `AbortSignal.any`: Safari 16.4 and Chrome 111 do not have it.
      const controller = new AbortController()
      const stop = () => controller.abort()
      const limit = setTimeout(stop, CHECK_LIMIT_MS)
      signal.addEventListener('abort', stop, { once: true })
      try {
        await ask(controller.signal)
        return true
      } finally {
        clearTimeout(limit)
      }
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
  // With `restarting`, so the answer from before a restart is forgotten. The database does not restart and keeps its own.
  const backend = useCheck(['backend', restarting], askBackend, !restarting)
  // It reads the owner from the database, and needs no sign-in, which would read the database first.
  const database = useCheck(['database'], getAuthStatus, !restarting)
  const mcp = useCheck(['mcp', restarting], askMcp, !restarting)

  return {
    backend: restarting ? 'restarting' : backend,
    mcp: restarting ? 'restarting' : mcp,
    database,
  }
}
