'use client'

import { Fragment, type ReactNode, type RefObject } from 'react'
import Link from 'next/link'
import { ChevronRight } from 'lucide-react'
import { DetailList } from '@/components/detail-list'
import { errorRate } from '@/components/figure-card'
import { RecentSessions } from '@/components/sessions/recent-sessions'
import { SidePane } from '@/components/side-pane'
import { StatusIndicator } from '@/components/status-indicator'
import { Button } from '@/components/ui/button'
import { Collapsible, CollapsibleContent, CollapsibleTrigger } from '@/components/ui/collapsible'
import { useAgentChat } from '@/hooks/useAgentChat'
import { useRecentSessions } from '@/hooks/useRecentSessions'
import { AGENT_ORIGIN, AGENT_STATUS, agentName, agentStatusKey, type AgentRow } from '@/lib/agent-list-state'
import { routes } from '@/lib/routes'
import { formatAgo } from '@/lib/session-format'
import { SetupNote, TechnicalDetails } from './agent-details'
import { AgentRuleValue } from './agent-rule'

const DETAILS = 'grid-cols-[128px_minmax(0,1fr)] max-md:grid-cols-[112px_minmax(0,1fr)]'
export const NOT_USED = 'Not in the last 30 days'

/** The id of an agent's name in a list, which gets the focus back from the pane. */
export const agentRowId = (agentId: string) => `agent-${agentId}`

/** The side pane of a list of agents, with arrows through `rows`. It shows the list's own `row`, so both always agree. */
export function AgentPane({ ref, row, rows, now, onOpen, focusFallback }: {
  ref: RefObject<HTMLDivElement | null>
  row: AgentRow
  rows: AgentRow[]
  /** When the figures were read. */
  now: number
  /** null closes it. */
  onOpen: (agentId: string | null) => void
  /** Gets the focus when the pane closes and its row is gone. */
  focusFallback: () => HTMLElement | null | undefined
}) {
  const id = row.agent.agent_id
  const at = rows.findIndex(({ agent }) => agent.agent_id === id)
  return (
    <SidePane
      ref={ref}
      kind="Agent"
      id={id}
      title={agentName(row.agent)}
      openHref={routes.agent(id)}
      position={at < 0 ? undefined : `${at + 1} of ${rows.length}`}
      onPrevious={at > 0 ? () => onOpen(rows[at - 1].agent.agent_id) : undefined}
      onNext={at >= 0 && at < rows.length - 1 ? () => onOpen(rows[at + 1].agent.agent_id) : undefined}
      onClose={() => onOpen(null)}
      returnFocus={() => (document.getElementById(agentRowId(id)) ?? focusFallback())?.focus()}
    >
      <Details row={row} now={now} />
    </SidePane>
  )
}

function Details({ row: { agent, groups, usage }, now }: { row: AgentRow; now: number }) {
  const chat = useAgentChat()
  const sessions = useRecentSessions({ agentIds: [agent.agent_id] })
  const rows: [string, ReactNode][] = [['Origin', AGENT_ORIGIN[agent.source]]]
  if (groups) {
    rows.push(['Groups', groups.length ? groups.map(({ group_id: groupId, name }, index) => (
      <Fragment key={groupId}>{index ? ', ' : null}<Link href={routes.group(groupId)} className="text-link underline-offset-[3px] hover:underline">{name}</Link></Fragment>
    )) : 'None'])
  }
  if (usage !== undefined) {
    rows.push(
      ['Sessions', `${usage?.sessions || 'None'} in the last 30 days`],
      ['Error rate', (usage && errorRate(usage.finished, usage.failed)) ?? '—'],
      ['Last used', usage ? <time key="used" dateTime={usage.last_session_at}>{formatAgo(usage.last_session_at, now)}</time> : NOT_USED],
    )
  }
  rows.push(['Permission', <AgentRuleValue key="rule" agentId={agent.agent_id} />])
  return (
    <>
      {agent.description ? <p className="wrap-anywhere">{agent.description}</p> : null}
      <div className="flex flex-wrap items-center gap-x-3.5 gap-y-2">
        <StatusIndicator view={AGENT_STATUS[agentStatusKey(agent)]} className="gap-[7px] text-[13px]" />
        {agent.status === 'active' ? <Button size="console" onClick={() => chat(agent)}>Chat</Button> : null}
        <SetupNote agent={agent} />
      </div>
      <DetailList className={DETAILS} rows={rows} />
      {agent.skills.length ? (
        <section aria-label="Skills">
          <h3 className="mb-2.5 text-xs text-muted-foreground">Skills</h3>
          <ul className="flex flex-wrap gap-2">
            {agent.skills.map(skill => <li key={skill.id} className="rounded-md bg-muted px-2.5 py-1 text-[13px] wrap-anywhere">{skill.name}</li>)}
          </ul>
        </section>
      ) : null}
      <RecentSessions list={sessions} />
      <Collapsible>
        <CollapsibleTrigger className="group flex cursor-pointer items-center gap-[7px] text-[13px] text-muted-foreground hover:text-foreground max-md:min-h-11">
          <ChevronRight aria-hidden="true" className="size-3.5 group-data-[state=open]:rotate-90" />Technical details
        </CollapsibleTrigger>
        <CollapsibleContent className="pt-3 pl-[21px]">
          <TechnicalDetails agent={agent} className={DETAILS} />
        </CollapsibleContent>
      </Collapsible>
    </>
  )
}
