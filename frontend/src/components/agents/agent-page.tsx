'use client'

import { useEffect, useRef, useState, type ReactNode } from 'react'
import Link from 'next/link'
import { useRouter } from 'next/navigation'
import { useMutation, useQuery, useQueryClient } from '@tanstack/react-query'
import { MessageCircle } from 'lucide-react'
import { toast } from 'sonner'
import { ConfirmDialog } from '@/components/confirm-dialog'
import { errorRate, FigureCard, finishedNote } from '@/components/figure-card'
import { LoadError } from '@/components/load-error'
import { SessionsTable } from '@/components/sessions/sessions-table'
import { StatusIndicator } from '@/components/status-indicator'
import {
  Breadcrumb, BreadcrumbItem, BreadcrumbLink, BreadcrumbList, BreadcrumbPage, BreadcrumbSeparator,
} from '@/components/ui/breadcrumb'
import { Button } from '@/components/ui/button'
import { Skeleton } from '@/components/ui/skeleton'
import { Tabs, TabsContent, TabsList, TabsTrigger } from '@/components/ui/tabs'
import { useAgentChat } from '@/hooks/useAgentChat'
import { useAgentRows } from '@/hooks/useAgentRows'
import { useAgentSessions } from '@/hooks/useAgentSessions'
import { useUrlState } from '@/hooks/useUrlState'
import { AGENT_ORIGIN, AGENT_STATUS, agentName, agentStatusKey } from '@/lib/agent-list-state'
import { ApiError } from '@/lib/api-client'
import { deleteAgent, getAgent } from '@/lib/api/agent'
import { useUser } from '@/lib/auth'
import { routes } from '@/lib/routes'
import { formatAgo } from '@/lib/session-format'
import { applySessionListState, DEFAULT_SESSION_LIST_STATE, sessionName } from '@/lib/session-list-state'
import type { Agent } from '@/lib/types/agent'
import { SetupNote, TechnicalDetails } from './agent-details'
import { AgentAvatar } from './agent-avatar'
import { NOT_USED } from './agent-pane'

const ORIGIN: Record<Agent['source'], string> = { ...AGENT_ORIGIN, cloud: 'Remote agent', local: 'Local agent' }
const LINK = 'text-link underline-offset-[3px] hover:underline'
const TABLE = 'max-w-[820px] grid-cols-[180px_minmax(0,1fr)] gap-0 text-[13.5px] max-md:grid-cols-[112px_minmax(0,1fr)] [&>*]:border-b [&>*]:py-[11px] [&>:nth-last-child(-n+2)]:border-b-0'

const parseTab = (params: URLSearchParams) => ({ tab: params.get('tab') === 'sessions' ? 'sessions' : 'overview' })
const serializeTab = ({ tab }: { tab: string }) => (tab === 'sessions' ? 'tab=sessions' : '')

const isGone = (error: unknown) => error instanceof ApiError && error.status === 404

/** The agent; it fails with a 404 when there is none anymore. */
async function readAgent(agentId: string): Promise<Agent> {
  const { agent, status_code: status = 500 } = await getAgent(agentId)
  if (!agent) throw new ApiError(status, 'No agent')
  if (agent.status === 'deleted') throw new ApiError(404, 'The agent is deleted')
  return agent
}

function PageShell({ title, children }: { title?: string; children: ReactNode }) {
  return (
    <div className="flex flex-col gap-6 px-8 pt-[30px] pb-12 max-md:px-3.5 max-md:pt-5">
      <Breadcrumb className="-mb-3.5">
        <BreadcrumbList className="flex-nowrap gap-2 text-[13px] sm:gap-2">
          <BreadcrumbItem><BreadcrumbLink asChild><Link href={routes.agents}>Agents</Link></BreadcrumbLink></BreadcrumbItem>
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

/** One agent. Mount it new for each. */
export function AgentPage({ agentId }: { agentId: string }) {
  const { user } = useUser()
  const router = useRouter()
  const queryClient = useQueryClient()
  const chat = useAgentChat()
  const [{ tab }, update] = useUrlState(parseTab, serializeTab)
  const { rows, groups, usage } = useAgentRows()
  const sessions = useAgentSessions(agentId)

  // From the start of a removal until it fails the agent is not read again: it
  // would read as gone before the page leaves.
  const [removing, setRemoving] = useState(false)
  const read = useQuery({
    queryKey: ['agent', agentId],
    queryFn: () => readAgent(agentId),
    enabled: !removing,
    retry: false,
    refetchInterval: 30_000,
    refetchOnWindowFocus: true,
  })
  const removed = useRef(false)
  useEffect(() => () => {
    if (removed.current) queryClient.removeQueries({ queryKey: ['agent', agentId] })
  }, [queryClient, agentId])
  const remove = useMutation({
    mutationFn: async () => {
      if (!(await deleteAgent({ agent_id: agentId })).success) throw new Error('Not removed')
    },
    onMutate: () => setRemoving(true),
    onError: () => {
      setRemoving(false)
      toast.error("The agent couldn't be removed. Try again.")
    },
    onSuccess: () => {
      removed.current = true
      void queryClient.invalidateQueries({ queryKey: ['networks'] })
      void queryClient.invalidateQueries({ queryKey: ['agents'] })
      router.replace(routes.agents)
      toast.success(`${agent ? agentName(agent) : 'The agent'} removed.`)
    },
  })

  // The read also asks the agent whether it is there, which takes a while when
  // it is not. The list's copy shows meanwhile.
  const agent = read.data ?? rows?.find(row => row.agent.agent_id === agentId)?.agent
  if (isGone(read.error)) {
    return (
      <PageShell>
        <div className="flex flex-col items-start gap-2.5 text-[13.5px]">
          <h1 className="font-title text-[23px]">This agent isn&apos;t here anymore.</h1>
          <p className="flex flex-wrap gap-x-4 gap-y-1">
            <Link href={routes.agents} className={LINK}>All agents</Link>
            <Link href={routes.sessionsWith({ agent: agentId })} className={LINK}>Its sessions</Link>
          </p>
        </div>
      </PageShell>
    )
  }
  if (!agent) {
    return (
      <PageShell>
        {read.isError
          ? <LoadError onRetry={() => { void read.refetch() }}>This agent couldn&apos;t load.</LoadError>
          : <Skeleton role="status" aria-label="Loading agent" className="h-24" />}
      </PageShell>
    )
  }

  const name = agentName(agent)
  const online = agent.status === 'active'
  const memberOf = groups?.filter(group => group.agents.includes(agentId)) ?? []
  const docs = agent.documentation_url
  const figures = usage.data ? usage.data.agents.find(({ agent_id: id }) => id === agentId) ?? { sessions: 0, finished: 0, failed: 0, last_session_at: null } : null
  const newest = applySessionListState(sessions.sessions, DEFAULT_SESSION_LIST_STATE).at(0)
  const tabs = [['overview', 'Overview'], ['sessions', figures ? `Sessions (${figures.sessions})` : 'Sessions']]

  return (
    <PageShell title={name}>
      <header className="flex flex-wrap items-start justify-between gap-4">
        <div className="flex min-w-0 flex-1 gap-3.5">
          <AgentAvatar agentId={agentId} large />
          <div className="flex min-w-0 flex-col gap-1 text-[13px] text-muted-foreground">
            <div className="flex flex-wrap items-center gap-x-3.5 gap-y-2 text-foreground">
              <h1 className="min-w-0 font-title text-[29px] leading-tight wrap-anywhere">{name}</h1>
              <StatusIndicator view={AGENT_STATUS[agentStatusKey(agent)]} className="gap-[7px] text-[13px]" />
              {online ? <Button size="console" onClick={() => chat(agent)}>Chat</Button> : null}
            </div>
            {agent.description ? <p className="wrap-anywhere">{agent.description}</p> : null}
            <p className="flex flex-wrap gap-x-3 gap-y-0.5">
              <span>{ORIGIN[agent.source]}</span>
              {memberOf.map(({ group_id: id, name: groupName }) => (
                <Link key={id} href={routes.networkWith(new URLSearchParams({ select: `subnet:${id}` }).toString())} className={LINK}>{groupName}</Link>
              ))}
              {/* The card's own text: only a web address is a link. */}
              {docs && /^https?:\/\//i.test(docs) ? <a href={docs} target="_blank" rel="noopener noreferrer" className={LINK}>Documentation</a> : null}
            </p>
            <SetupNote agent={agent} />
          </div>
        </div>
        {agent.source === 'cloud' && agent.provider_id && agent.provider_id === user?.id ? (
          <ConfirmDialog
            trigger={<Button variant="destructive" size="console">Remove</Button>}
            title={`Remove ${name}?`}
            text="Clients can no longer send messages to it. Past sessions stay."
            action="Remove"
            destructive
            disabled={removing}
            onConfirm={() => remove.mutate()}
          />
        ) : null}
      </header>

      <Tabs value={tab} onValueChange={next => update({ tab: next })} className="gap-6">
        <TabsList variant="line" aria-label="Sections" className="w-full justify-start gap-[22px] border-b p-0 group-data-[orientation=horizontal]/tabs:h-auto">
          {tabs.map(([value, label]) => (
            <TabsTrigger
              key={value}
              value={value}
              className="h-auto flex-none rounded-none px-0 pt-2 pb-2.5 text-[13.5px] font-normal group-data-[orientation=horizontal]/tabs:after:-bottom-px max-md:min-h-11"
            >
              {label}
            </TabsTrigger>
          ))}
        </TabsList>

        <TabsContent value="overview" className="@container flex flex-col gap-[34px]">
          {usage.isError && !figures ? <LoadError onRetry={() => { void usage.refetch() }}>The figures couldn&apos;t load.</LoadError> : (
            <div className="grid gap-4 @min-[640px]:grid-cols-3">
              {!figures ? Array.from({ length: 3 }, (_, index) => <Skeleton key={index} className="h-[122px] rounded-xl" />) : (
                <>
                  <FigureCard title="Sessions" info="Sessions that had activity in the last 30 days." value={figures.sessions} note="Last 30 days" />
                  <FigureCard
                    title="Error rate"
                    info="The share of the sessions an agent finished work in where one of its messages failed."
                    value={errorRate(figures.finished, figures.failed) ?? '—'}
                    note={finishedNote(figures.finished, figures.failed)}
                  />
                  <FigureCard
                    title="Last used"
                    value={figures.last_session_at ? <time dateTime={figures.last_session_at}>{formatAgo(figures.last_session_at, usage.dataUpdatedAt)}</time> : '—'}
                    note={figures.last_session_at ? newest && <span className="block truncate">{sessionName(newest)}</span> : NOT_USED}
                  />
                </>
              )}
            </div>
          )}
          {agent.skills.length ? (
            <section aria-labelledby="skills">
              <h2 id="skills" className="mb-2 text-[15px] font-medium">What it can do</h2>
              {online && agent.skills.some(skill => skill.examples.length) ? <p className="text-[13px] text-muted-foreground">Pick an example to try it in a chat.</p> : null}
              <ul className="divide-y text-[13.5px]">
                {agent.skills.map(({ id, name: skill, description, examples: [example] }) => (
                  <li key={id} className="flex flex-wrap items-center justify-between gap-x-6 gap-y-2.5 py-3">
                    <div className="min-w-0 flex-[1_1_240px] wrap-anywhere">
                      <h3 className="font-normal">{skill}</h3>
                      {description ? <p className="text-[13px] text-muted-foreground">{description}</p> : null}
                    </div>
                    {online && example ? (
                      <Button variant="outline" size="console" className="max-w-full font-normal" onClick={() => chat(agent, example)}>
                        <MessageCircle aria-hidden="true" /><span className="truncate">{example}</span>
                      </Button>
                    ) : null}
                  </li>
                ))}
              </ul>
            </section>
          ) : null}
          <section aria-labelledby="technical">
            <h2 id="technical" className="mb-2 text-[15px] font-medium">Technical details</h2>
            <TechnicalDetails agent={agent} className={TABLE} />
            {agent.source === 'local' ? <p className="mt-3 text-[13px] text-muted-foreground">Hybro removes a local agent by itself after it has been stopped for a while.</p> : null}
          </section>
        </TabsContent>

        <TabsContent value="sessions" className="flex flex-col gap-4">
          <SessionsTable list={sessions} empty="No client has used it in the last 30 days." focusFallback={() => document.querySelector<HTMLElement>('[role=tab][data-state=active]')} />
          <Link href={routes.sessionsWith({ agent: agentId })} className={`w-fit text-[13.5px] ${LINK}`}>All sessions with this agent</Link>
        </TabsContent>
      </Tabs>
    </PageShell>
  )
}
