'use client'

import { useRef, useState, type Ref } from 'react'
import Link from 'next/link'
import { useRouter } from 'next/navigation'
import { Component, Ellipsis, Pencil, Trash2 } from 'lucide-react'
import { WIDE_DETAILS } from '@/components/clients/client-details'
import { DetailList } from '@/components/detail-list'
import { LineTabs } from '@/components/line-tabs'
import { LoadError } from '@/components/load-error'
import { PageSection, PageShell } from '@/components/page-shell'
import { SessionsTable } from '@/components/sessions/sessions-table'
import { Button } from '@/components/ui/button'
import { DropdownMenu, DropdownMenuContent, DropdownMenuItem, DropdownMenuTrigger } from '@/components/ui/dropdown-menu'
import { Skeleton } from '@/components/ui/skeleton'
import { useGroupChat } from '@/hooks/useAgentChat'
import { useGroupRows } from '@/hooks/useGroupRows'
import { usePageTab } from '@/hooks/usePageTab'
import type { SessionList } from '@/hooks/useSessions'
import { groupSize, isOnline, type GroupRow } from '@/lib/group-rows'
import { routes } from '@/lib/routes'
import { groupDescription } from '@/lib/use-case-team'
import { GroupMembers } from './group-members'
import { GroupId, SESSION_AGENTS, useGroupSessions } from './group-pane'
import { DeleteGroupWindow, GroupWindow } from './group-windows'

const PARENT = { name: 'Groups', href: routes.groups }

function GroupMenu({ button, name, onEdit, onDelete }: { button: Ref<HTMLButtonElement>; name: string; onEdit: () => void; onDelete: () => void }) {
  return (
    <DropdownMenu>
      <DropdownMenuTrigger asChild>
        <Button ref={button} variant="ghost" size="iconSm" aria-label={`Actions for ${name}`} className="max-md:size-11 [&_svg]:size-[18px]"><Ellipsis aria-hidden="true" /></Button>
      </DropdownMenuTrigger>
      <DropdownMenuContent align="end" className="min-w-[150px]">
        <DropdownMenuItem onSelect={onEdit}><Pencil aria-hidden="true" />Edit</DropdownMenuItem>
        <DropdownMenuItem variant="destructive" onSelect={onDelete}><Trash2 aria-hidden="true" />Delete</DropdownMenuItem>
      </DropdownMenuContent>
    </DropdownMenu>
  )
}

function Overview({ row }: { row: GroupRow }) {
  return (
    <>
      <PageSection title="Agents"><GroupMembers members={row.members} /></PageSection>
      <PageSection title="Technical details">
        <DetailList className={WIDE_DETAILS} rows={[['Group ID', <GroupId key="id" id={row.group.group_id} />]]} />
        <p className="mt-2.5 text-[13px] text-muted-foreground">A client can pass this ID to use only these agents.</p>
      </PageSection>
    </>
  )
}

function Sessions({ row: { members }, list }: { row: GroupRow; list: SessionList }) {
  // Without an agent the list would be of every session, so there is none.
  if (!members.length) return <p className="text-[13.5px] text-muted-foreground">No agents, so no sessions.</p>
  return (
    <>
      <SessionsTable
        list={list}
        empty="No client has used its agents in the last 30 days."
        focusFallback={() => document.querySelector<HTMLElement>('[role=tab][data-state=active]')}
      />
      {members.length > SESSION_AGENTS ? <p className="text-[13px] text-muted-foreground">{`These are the sessions of its first ${SESSION_AGENTS} agents.`}</p> : null}
    </>
  )
}

/** One group. Mount it new for each. */
export function GroupPage({ groupId }: { groupId: string }) {
  const router = useRouter()
  const chat = useGroupChat()
  const [tab, setTab] = usePageTab()
  const { rows, failed, retry, groupsReading, groupsFailed } = useGroupRows()
  const menu = useRef<HTMLButtonElement>(null)
  // The open window keeps its group: after a delete the page shows it until it is left.
  const [open, setOpen] = useState<{ action: 'edit' | 'delete'; row: GroupRow } | null>(null)
  const row = rows?.find(({ group }) => group.group_id === groupId) ?? open?.row
  const sessions = useGroupSessions(row)

  if (!row) {
    return (
      <PageShell parent={PARENT}>
        {failed || (rows && !groupsReading && groupsFailed) ? <LoadError onRetry={() => { void retry() }}>This group couldn&apos;t load.</LoadError>
          // A list read before may not know a new group.
          : !rows || groupsReading ? <Skeleton role="status" aria-label="Loading group" className="h-24" /> : (
            <div className="flex flex-col items-start gap-2.5 text-[13.5px]">
              <h1 className="font-title text-[23px]">This group isn&apos;t here anymore.</h1>
              <Link href={routes.groups} className="text-link underline-offset-[3px] hover:underline">All groups</Link>
            </div>
          )}
      </PageShell>
    )
  }

  const { group } = row
  const description = groupDescription(group)
  const opened = { onClose: () => setOpen(null), returnFocus: () => menu.current?.focus() }
  return (
    <PageShell parent={PARENT} title={group.name}>
      <header className="flex items-start justify-between gap-4">
        <div className="flex min-w-0 flex-1 gap-3.5">
          <span className="inline-flex size-[46px] shrink-0 items-center justify-center rounded-[11px] bg-secondary/70"><Component aria-hidden="true" className="size-[22px]" /></span>
          <div className="flex min-w-0 flex-col gap-1 text-[13px] text-muted-foreground">
            <div className="flex flex-wrap items-center gap-x-3.5 gap-y-2 text-foreground">
              <h1 className="min-w-0 font-title text-[29px] leading-tight wrap-anywhere">{group.name}</h1>
              {isOnline(row) ? <Button size="console" onClick={() => chat(group)}>Chat</Button> : null}
            </div>
            <p>{groupSize(row)}</p>
            {description ? <p className="wrap-anywhere">{description}</p> : null}
          </div>
        </div>
        <GroupMenu button={menu} name={group.name} onEdit={() => setOpen({ action: 'edit', row })} onDelete={() => setOpen({ action: 'delete', row })} />
      </header>
      <LineTabs
        label="Sections"
        tabs={[{ id: 'overview', label: 'Overview' }, { id: 'sessions', label: sessions.data ? `Sessions (${sessions.total})` : 'Sessions' }]}
        value={tab}
        onChange={setTab}
        className={tab === 'overview' ? 'flex flex-col gap-[34px] pt-6' : 'flex flex-col gap-4 pt-6'}
      >
        {tab === 'overview' ? <Overview row={row} /> : <Sessions row={row} list={sessions} />}
      </LineTabs>
      {open?.action === 'edit' ? <GroupWindow group={open.row.group} onSaved={opened.onClose} {...opened} /> : null}
      {open?.action === 'delete' ? <DeleteGroupWindow group={open.row.group} onDeleted={() => router.replace(routes.groups)} {...opened} /> : null}
    </PageShell>
  )
}
