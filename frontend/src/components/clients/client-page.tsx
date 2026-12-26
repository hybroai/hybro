'use client'

import { useId, useRef, useState, type ReactNode, type Ref } from 'react'
import Link from 'next/link'
import { Ban, Ellipsis, Pencil, RefreshCw } from 'lucide-react'
import { AgentAvatar } from '@/components/agents/agent-avatar'
import { programOf, ProgramSetup } from '@/components/connect/program-setup'
import { useCopy } from '@/components/connect/use-copy'
import { errorRate, FigureCard, finishedNote } from '@/components/figure-card'
import { LineTabs } from '@/components/line-tabs'
import { LoadError } from '@/components/load-error'
import { SessionsTable } from '@/components/sessions/sessions-table'
import { StatusIndicator } from '@/components/status-indicator'
import {
  Breadcrumb, BreadcrumbItem, BreadcrumbLink, BreadcrumbList, BreadcrumbPage, BreadcrumbSeparator,
} from '@/components/ui/breadcrumb'
import { Button } from '@/components/ui/button'
import { DropdownMenu, DropdownMenuContent, DropdownMenuItem, DropdownMenuTrigger } from '@/components/ui/dropdown-menu'
import { Skeleton } from '@/components/ui/skeleton'
import { useClients } from '@/hooks/useClients'
import { useClientSessions } from '@/hooks/useClientSessions'
import { useSessionUsage } from '@/hooks/useSessionUsage'
import { useUrlState } from '@/hooks/useUrlState'
import type { ClientView } from '@/lib/api/clients'
import { routes } from '@/lib/routes'
import { formatAgo } from '@/lib/session-format'
import { CLIENT_STATUS, clientStatus } from '@/lib/status'
import { aboutClient, clientFigures, clientName, clientVia, TechnicalDetails, useAgentNames, WIDE_DETAILS, type ClientFigures } from './client-details'
import { ClientActionWindow, type ClientAction } from './client-windows'

const LINK = 'text-link underline-offset-[3px] hover:underline'
const TITLE = 'mb-2 text-[15px] font-medium'

const parseTab = (params: URLSearchParams) => ({ tab: params.get('tab') === 'sessions' ? 'sessions' : 'overview' })
const serializeTab = ({ tab }: { tab: string }) => (tab === 'sessions' ? 'tab=sessions' : '')

function PageShell({ title, children }: { title?: string; children: ReactNode }) {
  return (
    <div className="flex flex-col gap-6 px-8 pt-[30px] pb-12 max-md:px-3.5 max-md:pt-5">
      <Breadcrumb className="-mb-3.5">
        <BreadcrumbList className="flex-nowrap gap-2 text-[13px] sm:gap-2">
          <BreadcrumbItem><BreadcrumbLink asChild><Link href={routes.clients}>Clients</Link></BreadcrumbLink></BreadcrumbItem>
          {title ? (
            <>
              <BreadcrumbSeparator />
              <BreadcrumbItem className="min-w-0"><BreadcrumbPage className="truncate text-muted-foreground">{title}</BreadcrumbPage></BreadcrumbItem>
            </>
          ) : null}
        </BreadcrumbList>
      </Breadcrumb>
      {children}
    </div>
  )
}

function Section({ title, children }: { title: string; children: ReactNode }) {
  const id = useId()
  return (
    <section aria-labelledby={id} className="max-w-[820px]">
      <h2 id={id} className={TITLE}>{title}</h2>
      {children}
    </section>
  )
}

function ClientMenu({ button, client, onAction }: { button: Ref<HTMLButtonElement>; client: ClientView; onAction: (action: ClientAction) => void }) {
  return (
    <DropdownMenu>
      <DropdownMenuTrigger asChild>
        <Button ref={button} variant="ghost" size="iconSm" aria-label={`Actions for ${client.name}`} className="max-md:size-11 [&_svg]:size-[18px]"><Ellipsis aria-hidden="true" /></Button>
      </DropdownMenuTrigger>
      <DropdownMenuContent align="end" className="min-w-[150px]">
        <DropdownMenuItem onSelect={() => onAction('rename')}><Pencil aria-hidden="true" />Rename</DropdownMenuItem>
        {client.has_token ? (
          <>
            <DropdownMenuItem onSelect={() => onAction('rotate')}><RefreshCw aria-hidden="true" />Rotate token</DropdownMenuItem>
            <DropdownMenuItem variant="destructive" onSelect={() => onAction('revoke')}><Ban aria-hidden="true" />Revoke</DropdownMenuItem>
          </>
        ) : null}
      </DropdownMenuContent>
    </DropdownMenu>
  )
}

function AgentRow({ usage: { agent_id: id, sessions, last_session_at: last }, agent, now }: {
  usage: ClientFigures['agents'][number]; agent: ReturnType<ReturnType<typeof useAgentNames>>; now: number
}) {
  const name = 'min-w-0 flex-1 truncate text-[13px] text-muted-foreground'
  return (
    <li className="group relative flex min-h-[47px] items-center gap-[11px] py-2 text-[13.5px]">
      <AgentAvatar agentId={id} />
      {!agent ? <span className="flex-1"><Skeleton className="h-5 w-32" /></span>
        : agent.gone ? <span className={name}>{agent.name}</span>
          // The link covers the whole row.
          : <Link href={routes.networkAgent(id)} className={`${name} underline-offset-[3px] group-hover:text-foreground group-hover:underline after:absolute after:inset-0`}>{agent.name}</Link>}
      <span className="w-[92px] shrink-0 text-right">{`${sessions} ${sessions === 1 ? 'session' : 'sessions'}`}</span>
      <time dateTime={last} className="w-24 shrink-0 text-right text-[13px] text-muted-foreground">{formatAgo(last, now)}</time>
    </li>
  )
}

function Overview({ client, now }: { client: ClientView; now: number }) {
  const usage = useSessionUsage()
  const agentName = useAgentNames()
  const figures = clientFigures(usage.data, client.client_id)
  const failed = usage.isError && !figures
  const { last_used_at: used } = client
  const via = clientVia(client)
  const [program, setProgram] = useState(() => programOf(client))
  const copy = useCopy()
  return (
    <>
      <div>
        {failed ? <LoadError onRetry={() => { void usage.refetch() }}>The figures couldn&apos;t load.</LoadError> : null}
        <div className="grid gap-4 @min-[640px]:grid-cols-3">
          {figures ? (
            <>
              <FigureCard title="Sessions" info="Sessions that had activity in the last 30 days." value={figures.sessions} note="Last 30 days" />
              <FigureCard
                title="Error rate"
                info="The share of this client's finished sessions that failed."
                value={errorRate(figures.finished, figures.failed) ?? '—'}
                note={finishedNote(figures.finished, figures.failed)}
              />
            </>
          ) : failed ? null : (
            <><Skeleton className="h-[122px] rounded-xl" /><Skeleton className="h-[122px] rounded-xl" /></>
          )}
          <FigureCard
            title="Last used"
            value={used ? <time dateTime={used}>{formatAgo(used, now)}</time> : 'Never'}
            note={!used ? 'It has not sent anything yet' : client.managed || !via ? via : `Through ${via}`}
          />
        </div>
      </div>
      {failed ? null : (
        <Section title="Agents it uses">
          {!figures ? <Skeleton className="h-[46px]" /> : figures.agents.length ? (
            <ul className="divide-y">{figures.agents.map(agent => <AgentRow key={agent.agent_id} usage={agent} agent={agentName(agent.agent_id)} now={usage.dataUpdatedAt} />)}</ul>
          ) : (
            <p className="text-[13.5px] text-muted-foreground">
              {used ? 'No agents in the last 30 days.' : 'No agents yet. They show up here when this client sends its first message.'}
            </p>
          )}
        </Section>
      )}
      {client.has_token && !client.managed ? (
        <Section title="Connect this client">
          <ProgramSetup copy={copy} program={program} onProgram={setProgram} />
          <p className="mt-2.5 text-[13px] text-muted-foreground">Replace &lt;client token&gt; with its token. A token is shown only once. If you lost it, rotate it.</p>
          <Link href={routes.connectWith(program)} className={`mt-2.5 inline-block text-[13px] ${LINK}`}>More on Connect</Link>
        </Section>
      ) : null}
      <Section title="Technical details"><TechnicalDetails client={client} now={now} className={WIDE_DETAILS} /></Section>
    </>
  )
}

function Sessions({ clientId }: { clientId: string }) {
  return (
    <>
      <SessionsTable
        list={useClientSessions(clientId)}
        empty="No sessions in the last 30 days."
        focusFallback={() => document.querySelector<HTMLElement>('[role=tab][data-state=active]')}
      />
      <Link href={routes.sessionsWith({ client: clientId, updated: '30d' })} className={`w-fit text-[13.5px] ${LINK}`}>Open in Sessions</Link>
    </>
  )
}

/** One client. Mount it new for each. */
export function ClientPage({ clientId }: { clientId: string }) {
  const { data, dataUpdatedAt: now, isError, isFetchedAfterMount, refetch } = useClients(true, 15_000)
  const client = data?.clients.find(({ client_id: id }) => id === clientId)
  const figures = clientFigures(useSessionUsage().data, clientId)
  const [{ tab }, update] = useUrlState(parseTab, serializeTab)
  const menu = useRef<HTMLButtonElement>(null)
  // The open window. It keeps its client: a list without it must not close the
  // window, which can hold a new token.
  const [open, setOpen] = useState<{ action: ClientAction; client: ClientView } | null>(null)

  return (
    <>
      {client ? (
        <PageShell title={clientName(client)}>
          <header className="flex items-start justify-between gap-4">
            <div className="flex min-w-0 flex-col gap-1">
              <div className="flex flex-wrap items-center gap-x-3.5 gap-y-2">
                <h1 className="min-w-0 font-title text-[29px] leading-tight wrap-anywhere">{clientName(client)}</h1>
                <StatusIndicator view={CLIENT_STATUS[clientStatus(client)]} className="gap-[7px] text-[13px]" />
              </div>
              <p className="text-[13px] text-muted-foreground">{aboutClient(client, now)}</p>
            </div>
            {client.managed ? null : <ClientMenu button={menu} client={client} onAction={action => setOpen({ action, client })} />}
          </header>
          <LineTabs
            label="Sections"
            tabs={[{ id: 'overview', label: 'Overview' }, { id: 'sessions', label: figures ? `Sessions (${figures.sessions})` : 'Sessions' }]}
            value={tab}
            onChange={next => update({ tab: next })}
            className={tab === 'overview' ? '@container flex flex-col gap-[34px] pt-6' : 'flex flex-col gap-4 pt-6'}
          >
            {tab === 'overview' ? <Overview client={client} now={now} /> : <Sessions clientId={clientId} />}
          </LineTabs>
        </PageShell>
      ) : (
        <PageShell>
          {isError ? <LoadError onRetry={() => { void refetch() }}>This client couldn&apos;t load.</LoadError>
            // A list read before may not know a new client.
            : isFetchedAfterMount ? <p className="text-[13.5px]">This client was not found.</p>
              : <Skeleton role="status" aria-label="Loading client" className="h-24" />}
        </PageShell>
      )}
      {open ? (
        <ClientActionWindow
          action={open.action}
          client={open.client}
          onClose={() => setOpen(null)}
          returnFocus={() => menu.current?.focus()}
        />
      ) : null}
    </>
  )
}
