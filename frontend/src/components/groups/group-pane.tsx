'use client'

import type { RefObject } from 'react'
import { ChevronRight } from 'lucide-react'
import { CopyButton } from '@/components/copy-button'
import { DetailList } from '@/components/detail-list'
import { RecentSessions } from '@/components/sessions/recent-sessions'
import { SidePane } from '@/components/side-pane'
import { Button } from '@/components/ui/button'
import { Collapsible, CollapsibleContent, CollapsibleTrigger } from '@/components/ui/collapsible'
import { useGroupChat } from '@/hooks/useAgentChat'
import { useRecentSessions } from '@/hooks/useRecentSessions'
import { isOnline, type GroupRow } from '@/lib/group-rows'
import { routes } from '@/lib/routes'
import { groupDescription } from '@/lib/use-case-team'
import { GroupMembers } from './group-members'

/** The sessions route takes this many agents. */
export const SESSION_AGENTS = 100

/** The sessions of a group: of its first agents, and none are asked for without an agent. */
export const useGroupSessions = (row?: GroupRow) => useRecentSessions({ agentIds: row?.members.slice(0, SESSION_AGENTS).map(({ id }) => id) ?? [] })

export function GroupId({ id }: { id: string }) {
  return (
    <span className="flex min-w-0 items-center gap-1">
      <span className="min-w-0 font-mono text-xs leading-[inherit] wrap-anywhere">{id}</span>
      <CopyButton value={id} label="Copy group ID" />
    </span>
  )
}

/** The side pane of a group, with arrows through `rows`. */
export function GroupPane({ ref, row, rows, onOpen, returnFocus }: {
  ref: RefObject<HTMLDivElement | null>
  row: GroupRow
  rows: GroupRow[]
  /** null closes it. */
  onOpen: (groupId: string | null) => void
  /** Gives the focus back after it closed. */
  returnFocus: () => void
}) {
  const { group } = row
  const at = rows.findIndex(item => item.group.group_id === group.group_id)
  return (
    <SidePane
      ref={ref}
      kind="Group"
      id={group.group_id}
      title={group.name}
      openHref={routes.group(group.group_id)}
      position={at < 0 ? undefined : `${at + 1} of ${rows.length}`}
      onPrevious={at > 0 ? () => onOpen(rows[at - 1].group.group_id) : undefined}
      onNext={at >= 0 && at < rows.length - 1 ? () => onOpen(rows[at + 1].group.group_id) : undefined}
      onClose={() => onOpen(null)}
      returnFocus={returnFocus}
    >
      <Details row={row} />
    </SidePane>
  )
}

function Details({ row }: { row: GroupRow }) {
  const chat = useGroupChat()
  const sessions = useGroupSessions(row)
  const { group, members } = row
  const description = groupDescription(group)
  return (
    <>
      {description ? <p className="wrap-anywhere">{description}</p> : null}
      {isOnline(row) ? <Button size="console" className="w-fit" onClick={() => chat(group)}>Chat</Button> : null}
      <section aria-label="Agents">
        <h3 className="mb-1 text-xs text-muted-foreground">Agents</h3>
        <GroupMembers members={members} />
      </section>
      {members.length ? <RecentSessions list={sessions} /> : null}
      <Collapsible>
        <CollapsibleTrigger className="group flex cursor-pointer items-center gap-[7px] text-[13px] text-muted-foreground hover:text-foreground max-md:min-h-11">
          <ChevronRight aria-hidden="true" className="size-3.5 group-data-[state=open]:rotate-90" />Technical details
        </CollapsibleTrigger>
        <CollapsibleContent className="pt-3 pl-[21px]">
          <DetailList rows={[['Group ID', <GroupId key="id" id={group.group_id} />]]} />
        </CollapsibleContent>
      </Collapsible>
    </>
  )
}
