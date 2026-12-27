'use client'

import { useMemo, useRef, useState } from 'react'
import Link from 'next/link'
import { ChartColumn } from 'lucide-react'
import { AgentAvatar } from '@/components/agents/agent-avatar'
import { AgentPane, agentRowId } from '@/components/agents/agent-pane'
import { TokenRequirementNotice } from '@/components/connect/token-requirement'
import { ColumnHeader, DataRow } from '@/components/data-table'
import { errorRate, FigureCard, finishedNote, InfoTip } from '@/components/figure-card'
import { FilterBox } from '@/components/filter-box'
import { LoadError } from '@/components/load-error'
import { PageHeader } from '@/components/page-header'
import { OverviewSetupBanner } from '@/components/setup/setup-banner'
import { Button } from '@/components/ui/button'
import { Skeleton } from '@/components/ui/skeleton'
import { useAgentRows } from '@/hooks/useAgentRows'
import { useSessions } from '@/hooks/useSessions'
import { useSetupStatus } from '@/hooks/useSetupStatus'
import { agentName, byName, type AgentRow } from '@/lib/agent-list-state'
import type { SessionUsage } from '@/lib/api/session'
import { useUser } from '@/lib/auth'
import { routes } from '@/lib/routes'
import { formatAgo } from '@/lib/session-format'
import { cn } from '@/lib/utils'
import { useNotificationsStore } from '@/stores/notifications-store'
import { SessionsChart } from './sessions-chart'

const LINK = 'text-[13.5px] text-link underline-offset-[3px] hover:underline max-md:flex max-md:min-h-11 max-md:items-center'
const TITLE = 'text-[15px] font-medium'
// As in the other tables: a column without room is in the line below the name.
const NEWEST = { cell: 'hidden w-[22%] pl-10! @min-[620px]:table-cell', note: '@min-[620px]:hidden' }
const NUMBER = 'text-right tabular-nums'

export function OverviewPage() {
  const { rows, failed, retry, usage } = useAgentRows()
  const setup = useSetupStatus()
  const agents = useMemo(() => rows?.toSorted((a, b) => (b.usage?.sessions ?? 0) - (a.usage?.sessions ?? 0) || byName(a, b)), [rows])
  const figures = usage.data

  return (
    <div className="flex flex-col gap-6 px-8 pt-[30px] pb-12 max-md:px-3.5 max-md:pt-5">
      <PageHeader title="Overview" description="What your agents did in the last 30 days." />
      <OverviewSetupBanner />
      <TokenRequirementNotice />
      {usage.isError && !figures ? (
        // While Hybro starts both reads fail, and the setup status does not ask again by itself.
        <LoadError onRetry={() => { void usage.refetch(); void setup.refetch() }}>The figures couldn&apos;t load.</LoadError>
      ) : (
        <div className="@container flex flex-col gap-6">
          <div className="grid gap-4 @min-[640px]:grid-cols-3">
            {!figures ? Array.from({ length: 3 }, (_, index) => <Skeleton key={index} className="h-[122px] rounded-xl" />) : (
              <>
                <FigureCard title="Sessions" info="Sessions that had activity in the last 30 days." value={figures.sessions} note="Last 30 days" />
                <FigureCard
                  title="Error rate"
                  info="The share of finished sessions that failed. Sessions that still run, wait, or were rejected or denied do not count."
                  value={errorRate(figures.finished, figures.failed) ?? '—'}
                  note={finishedNote(figures.finished, figures.failed)}
                  href={figures.failed ? routes.sessionsWith({ updated: '30d', failed: true }) : undefined}
                />
                {agents
                  ? <FigureCard title="Agents" value={agents.filter(row => row.usage).length} note="With sessions in the last 30 days" />
                  : failed ? null : <Skeleton className="h-[122px] rounded-xl" />}
              </>
            )}
          </div>
          {figures ? <SessionsOverTime figures={figures} agents={agents ?? []} /> : <Skeleton className="h-[340px] rounded-xl" />}
        </div>
      )}
      <Agents rows={agents && (figures || usage.isError) ? agents : undefined} now={usage.dataUpdatedAt} showFigures={Boolean(figures) || !usage.isError} failed={failed} onRetry={() => { void retry() }} />
    </div>
  )
}

function SessionsOverTime({ figures, agents }: { figures: SessionUsage; agents: AgentRow[] }) {
  const { user } = useUser()
  const [asked, setAsked] = useState('')
  const chosen = agents.find(({ agent }) => agent.agent_id === asked)
  const shown = chosen ? chosen.usage : figures
  return (
    <section aria-labelledby="sessions-over-time">
      <div className="mb-1.5 flex flex-wrap items-start justify-between gap-x-4 gap-y-2">
        <div>
          <h2 id="sessions-over-time" className={TITLE}>Sessions over time</h2>
          <p className="mt-[3px] text-[13px] text-muted-foreground">Sessions per day in the last 30 days.</p>
        </div>
        <div className="flex flex-wrap items-center gap-2">
          <FilterBox
            label="Agent"
            value={chosen ? [asked] : []}
            options={agents.toSorted(byName).map(({ agent }) => ({ value: agent.agent_id, label: agentName(agent) }))}
            onChange={([value = '']) => setAsked(value)}
            anyLabel="All"
          />
          <Link href={routes.sessionsWith({ agent: chosen?.agent.agent_id, updated: '30d' })} className={LINK}>View sessions</Link>
        </div>
      </div>
      {shown?.sessions ? (
        <SessionsChart days={figures.days} sessions={shown.sessions_by_day} failed={shown.failed_by_day} />
      ) : (
        <div className="flex h-[270px] flex-col items-center justify-center gap-2.5 text-center text-[13.5px]">
          <ChartColumn aria-hidden="true" className="size-6 text-muted-foreground" />
          {chosen ? 'No sessions for this agent' : <NoSessions userId={user?.id ?? ''} />}
        </div>
      )}
    </section>
  )
}

/** Without a session in the last 30 days: were there older ones, or is this a new Hybro? */
function NoSessions({ userId }: { userId: string }) {
  const { data } = useSessions({ userId, enabled: Boolean(userId) })
  if (data?.total === 0) {
    return (
      <>
        No sessions yet
        <p className="text-muted-foreground">Connect a client, such as Claude Code, and its work shows up here.</p>
        <Button asChild variant="secondary" size="console" className="mt-1.5"><Link href={routes.connect}>Connect a client</Link></Button>
      </>
    )
  }
  return <>No sessions in the last 30 days{data ? <Link href={routes.sessions} className={LINK}>All sessions</Link> : null}</>
}

function Agents({ rows, now, showFigures, failed, onRetry }: { rows?: AgentRow[]; now: number; showFigures: boolean; failed: boolean; onRetry: () => void }) {
  const [open, setOpen] = useState<string | null>(null)
  const shown = open === null ? undefined : rows?.find(({ agent }) => agent.agent_id === open)
  const sidePane = useRef<HTMLDivElement>(null)
  const all = useRef<HTMLAnchorElement>(null)
  return (
    <section>
      <div className="mb-1.5 flex items-center justify-between gap-3">
        <h2 className={TITLE}>Agents</h2>
        <Link ref={all} href={routes.agents} className={LINK}>All agents</Link>
      </div>
      <div className="@container -mx-3 max-md:-mx-2">
        <table aria-label="Agents" className="w-full table-fixed border-separate border-spacing-0 text-[13.5px]">
          <thead>
            <tr>
              <ColumnHeader className="@min-[620px]:w-[46%]">Name</ColumnHeader>
              {showFigures ? (
                <>
                  <ColumnHeader className="w-20 text-right @min-[620px]:w-[15%]">Sessions</ColumnHeader>
                  <ColumnHeader className="w-[108px] text-right @min-[620px]:w-[17%]">
                    <span className="inline-flex items-center gap-1.5 whitespace-nowrap">
                      Error rate
                      <InfoTip about="Error rate of an agent">The share of the sessions an agent finished work in where one of its messages failed.</InfoTip>
                    </span>
                  </ColumnHeader>
                  <ColumnHeader className={NEWEST.cell}>Newest session</ColumnHeader>
                </>
              ) : null}
            </tr>
          </thead>
          <tbody>
            {!rows && !failed ? Array.from({ length: 5 }, (_, index) => (
              <tr key={index}><td colSpan={4} className="h-12 px-3 max-md:px-2"><Skeleton className="h-5" /></td></tr>
            )) : rows?.map(({ agent, usage }) => {
              const newest = usage ? <time dateTime={usage.last_session_at}>{formatAgo(usage.last_session_at, now)}</time> : null
              return (
                <DataRow
                  key={agent.agent_id}
                  id={agentRowId(agent.agent_id)}
                  href={routes.agent(agent.agent_id)}
                  name={agentName(agent)}
                  icon={<AgentAvatar agentId={agent.agent_id} icon={agent.icon_url} />}
                  note={newest ? <span className={cn('block truncate text-xs', NEWEST.note)}>{newest}</span> : null}
                  selected={agent.agent_id === open}
                  onQuickview={() => {
                    // Notifications would lie under or over this pane.
                    useNotificationsStore.getState().setOpen(false)
                    setOpen(agent.agent_id)
                    // An open pane takes the focus; after an arrow, the arrow keeps it.
                    sidePane.current?.focus()
                  }}
                >
                  {showFigures ? (
                    <>
                      <td className={NUMBER}>{usage?.sessions ?? 0}</td>
                      <td className={NUMBER}>{usage && errorRate(usage.finished, usage.failed) || '—'}</td>
                      <td className={cn('truncate', NEWEST.cell)}>{newest ?? '—'}</td>
                    </>
                  ) : null}
                </DataRow>
              )
            })}
          </tbody>
        </table>
      </div>
      {failed ? <LoadError onRetry={onRetry}>Agents couldn&apos;t load.</LoadError> : null}
      {rows?.length === 0 ? <p className="py-6 text-[13.5px] text-muted-foreground">No agents yet.</p> : null}
      {shown && rows ? <AgentPane ref={sidePane} row={shown} rows={rows} now={now} onOpen={setOpen} focusFallback={() => all.current} /> : null}
    </section>
  )
}
