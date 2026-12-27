'use client'

import type { ReactNode, RefObject } from 'react'
import { ChevronRight } from 'lucide-react'
import { DetailList } from '@/components/detail-list'
import { errorRate } from '@/components/figure-card'
import { LoadError } from '@/components/load-error'
import { RecentSessions } from '@/components/sessions/recent-sessions'
import { SidePane } from '@/components/side-pane'
import { StatusIndicator } from '@/components/status-indicator'
import { Collapsible, CollapsibleContent, CollapsibleTrigger } from '@/components/ui/collapsible'
import { Skeleton } from '@/components/ui/skeleton'
import { useRecentSessions } from '@/hooks/useRecentSessions'
import { useSessionUsage } from '@/hooks/useSessionUsage'
import type { ClientView } from '@/lib/api/clients'
import { routes } from '@/lib/routes'
import { formatAgo } from '@/lib/session-format'
import { CLIENT_STATUS, clientStatus } from '@/lib/status'
import { aboutClient, clientFigures, clientName, ClientVia, TechnicalDetails, useAgentNames } from './client-details'

const DETAILS = 'grid-cols-[128px_minmax(0,1fr)] max-md:grid-cols-[112px_minmax(0,1fr)]'

/** The id of a client's name in the list, which gets the focus back from the pane. */
export const clientRowId = (clientId: string) => `client-${clientId}`

/** The side pane of the list of clients, with arrows through `rows`. */
export function ClientPane({ ref, client, rows, now, onOpen, focusFallback }: {
  ref: RefObject<HTMLDivElement | null>
  client: ClientView
  rows: ClientView[]
  now: number
  /** null closes it. */
  onOpen: (clientId: string | null) => void
  /** Gets the focus when the pane closes and its row is gone. */
  focusFallback: () => HTMLElement | null | undefined
}) {
  const id = client.client_id
  const at = rows.findIndex(row => row.client_id === id)
  return (
    <SidePane
      ref={ref}
      kind="Client"
      id={id}
      title={clientName(client)}
      openHref={routes.client(id)}
      position={at < 0 ? undefined : `${at + 1} of ${rows.length}`}
      onPrevious={at > 0 ? () => onOpen(rows[at - 1].client_id) : undefined}
      onNext={at >= 0 && at < rows.length - 1 ? () => onOpen(rows[at + 1].client_id) : undefined}
      onClose={() => onOpen(null)}
      returnFocus={() => (document.getElementById(clientRowId(id)) ?? focusFallback())?.focus()}
    >
      <Details client={client} now={now} />
    </SidePane>
  )
}

function Details({ client, now }: { client: ClientView; now: number }) {
  const usage = useSessionUsage()
  const sessions = useRecentSessions({ clientIds: [client.client_id] })
  const agentName = useAgentNames()
  const figures = clientFigures(usage.data, client.client_id)
  const used = client.last_used_at
  const rows: [string, ReactNode][] = [
    ['Last used', used ? <time key="used" dateTime={used}>{formatAgo(used, now)}</time> : 'Never'],
    ['Last used through', <ClientVia key="via" client={client} />],
  ]
  if (figures) {
    const names = figures.agents.map(agent => agentName(agent.agent_id)?.name)
    rows.unshift(
      ['Agents', names.includes(undefined) ? <Skeleton key="agents" className="h-5" /> : names.join(', ') || (used ? 'None in the last 30 days' : 'None yet')],
      ['Sessions', `${figures.sessions || 'None'} in the last 30 days`],
      ['Error rate', errorRate(figures.finished, figures.failed) ?? '—'],
    )
  }
  return (
    <>
      <p className="text-muted-foreground">{aboutClient(client, now)}</p>
      <StatusIndicator view={CLIENT_STATUS[clientStatus(client)]} className="gap-[7px] text-[13px]" />
      <DetailList className={DETAILS} rows={rows} />
      {usage.isError && !figures ? <LoadError onRetry={() => { void usage.refetch() }}>The figures couldn&apos;t load.</LoadError> : null}
      <RecentSessions list={sessions} />
      <Collapsible>
        <CollapsibleTrigger className="group flex cursor-pointer items-center gap-[7px] text-[13px] text-muted-foreground hover:text-foreground max-md:min-h-11">
          <ChevronRight aria-hidden="true" className="size-3.5 group-data-[state=open]:rotate-90" />Technical details
        </CollapsibleTrigger>
        <CollapsibleContent className="pt-3 pl-[21px]">
          <TechnicalDetails client={client} now={now} className={DETAILS} />
        </CollapsibleContent>
      </Collapsible>
    </>
  )
}
