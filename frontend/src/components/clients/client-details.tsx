'use client'

import type { ReactNode } from 'react'
import { CopyButton } from '@/components/copy-button'
import { DetailList } from '@/components/detail-list'
import { useDirectory } from '@/hooks/useDirectory'
import type { ClientView } from '@/lib/api/clients'
import type { SessionUsage } from '@/lib/api/session'
import { formatDay, sessionClientName } from '@/lib/session-format'

export type ClientFigures = SessionUsage['clients'][number]

/** A list of facts over the width of a page. */
export const WIDE_DETAILS = 'max-w-[820px] grid-cols-[180px_minmax(0,1fr)] gap-0 text-[13.5px] max-md:grid-cols-[124px_minmax(0,1fr)] [&>*]:border-b [&>*]:py-[11px]'

export const clientName = (client: ClientView) => sessionClientName({ client })

/** The figures of a client. One without a session in the last 30 days is not in the answer. */
export function clientFigures(usage: SessionUsage | undefined, clientId: string): ClientFigures | undefined {
  return usage && (usage.clients.find(({ client_id: id }) => id === clientId) ?? { client_id: clientId, sessions: 0, finished: 0, failed: 0, agents: [] })
}

/** How a client reached Hybro last; null when that is not known. */
export function clientVia({ managed, last_used_via: via }: ClientView): string | null {
  if (managed) return 'Built in'
  return via && { api: 'HTTP API', mcp: 'MCP' }[via]
}

export function ClientVia({ client }: { client: ClientView }) {
  return clientVia(client) ?? <><span aria-hidden="true">—</span><span className="sr-only">Not known</span></>
}

export function clientCreated(client: ClientView, now: number): string {
  return client.managed ? 'With Hybro' : formatDay(client.created_at, now)
}

/** The line below the name of a client. */
export function aboutClient(client: ClientView, now: number): string {
  if (client.managed) return 'The chat in this console'
  if (!client.has_token) return 'Its token no longer works.'
  return `Created ${clientCreated(client, now).replace('Today', 'today')}`
}

export interface NamedAgent {
  name: string
  gone: boolean
  icon?: string | null
}

/** The names and icons of agents, which the figures do not have; null while they load. */
export function useAgentNames(): (agentId: string) => NamedAgent | null {
  const { directory, agentsLoading, agentsError } = useDirectory()
  return id => {
    const agent = directory.find(other => other.id === id)
    if (agent) return { name: agent.name, gone: false, icon: agent.icon }
    if (agentsLoading) return null
    return agentsError ? { name: id, gone: false } : { name: 'Deleted agent', gone: true }
  }
}

export function TechnicalDetails({ client, now, className }: { client: ClientView; now: number; className: string }) {
  const rows: [string, ReactNode][] = [
    ['Last used through', <ClientVia key="via" client={client} />],
    ['Token', client.managed ? 'Managed by Hybro' : client.has_token ? <>Ends in <span className="font-mono text-xs">{client.token_last4}</span></> : 'Revoked'],
    ['Created', clientCreated(client, now)],
    ['Client ID', (
      <span key="id" className="flex min-w-0 items-center gap-1">
        <span className="min-w-0 font-mono text-xs leading-[inherit] wrap-anywhere">{client.client_id}</span>
        <CopyButton value={client.client_id} label="Copy client ID" />
      </span>
    )],
  ]
  return <DetailList className={className} rows={rows} />
}
