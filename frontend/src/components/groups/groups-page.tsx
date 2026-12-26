'use client'

import { useMemo, useRef, useState, type MouseEvent } from 'react'
import { useRouter } from 'next/navigation'
import { Plus } from 'lucide-react'
import { NOT_USED } from '@/components/agents/agent-pane'
import { ColumnHeader, DataRow } from '@/components/data-table'
import { SearchBox } from '@/components/filter-box'
import { LoadError } from '@/components/load-error'
import { PageHeader } from '@/components/page-header'
import { Button } from '@/components/ui/button'
import { Skeleton } from '@/components/ui/skeleton'
import { useGroupRows } from '@/hooks/useGroupRows'
import { useUrlState } from '@/hooks/useUrlState'
import { groupSize, memberName, searchGroups, type GroupRow } from '@/lib/group-rows'
import { routes } from '@/lib/routes'
import { formatAgo } from '@/lib/session-format'
import { cn } from '@/lib/utils'
import { useNotificationsStore } from '@/stores/notifications-store'
import { GroupPane } from './group-pane'
import { GroupWindow } from './group-windows'

const parseState = (params: URLSearchParams) => ({ q: params.get('q') ?? '' })
const serializeState = ({ q }: { q: string }) => (q ? new URLSearchParams({ q }).toString() : '')

// As in the sessions table: columns go by the table's width, and one without
// room is in the line below the name.
const AGENTS = { cell: 'hidden w-[46%] @min-[620px]:table-cell', note: '@min-[620px]:hidden' }
const USED = { cell: 'hidden w-[166px] @min-[780px]:table-cell', note: '@min-[780px]:hidden' }
const SIZE = 'w-[96px] @min-[780px]:w-[13%]'

const rowId = (groupId: string) => `group-${groupId}`

function Row({ row, now, showUsed, selected, onQuickview }: { row: GroupRow; now: number; showUsed: boolean; selected: boolean; onQuickview: () => void }) {
  const { group, members, used } = row
  const names = members.map(memberName).join(', ')
  const last = used ? <time dateTime={used}>{formatAgo(used, now)}</time> : used === null ? NOT_USED : null
  return (
    <DataRow
      id={rowId(group.group_id)}
      selected={selected}
      onQuickview={onQuickview}
      href={routes.group(group.group_id)}
      name={group.name}
      note={(
        <span className={cn('block truncate text-xs', USED.note)}>
          {last}
          {names ? <span className={AGENTS.note}>{last ? ' · ' : null}{names}</span> : null}
        </span>
      )}
    >
      <td className="whitespace-nowrap">{groupSize(row)}</td>
      <td className={cn('max-w-0 truncate', AGENTS.cell)}>{names}</td>
      {showUsed ? <td className={cn('truncate', USED.cell)}>{last}</td> : null}
    </DataRow>
  )
}

/** The sets of agents that a client or a chat can use. */
export function GroupsPage() {
  const router = useRouter()
  const [{ q }, update] = useUrlState(parseState, serializeState)
  const { rows: all, failed, retry, usage } = useGroupRows()
  const rows = useMemo(() => searchGroups(all ?? [], q), [all, q])
  const showUsed = Boolean(usage.data) || !usage.isError

  const [open, setOpen] = useState<string | null>(null)
  // A group that left the list keeps its pane while Hybro still has it.
  const shown = open === null ? undefined : all?.find(({ group }) => group.group_id === open)
  const sidePane = useRef<HTMLDivElement>(null)
  const bar = useRef<HTMLDivElement>(null)
  const search = () => bar.current?.querySelector('input')
  const clear = (event: MouseEvent) => {
    update({ q: '' })
    // The button goes away, so the keyboard goes on from the search box. Not after
    // a tap (`detail` is 0 for a key), which would open a phone's keyboard.
    if (event.detail === 0) search()?.focus()
  }

  const addButton = useRef<HTMLButtonElement>(null)
  const [adding, setAdding] = useState(false)
  const add = () => setAdding(true)

  return (
    <div className="flex flex-col gap-6 px-8 pt-[30px] pb-12 max-md:px-3.5 max-md:pt-5">
      <PageHeader
        title="Groups"
        description="Sets of agents. A client or a chat can use a whole group."
        action={<Button ref={addButton} size="console" onClick={add}><Plus aria-hidden="true" />Create group</Button>}
      />
      <div className="flex flex-col gap-3">
        <div ref={bar} className="flex flex-wrap items-center gap-2">
          <SearchBox label="Search groups" value={q} onChange={value => update({ q: value })} />
          <span role="status" className="sr-only">{all ? `${rows.length} ${rows.length === 1 ? 'group' : 'groups'}${q.trim() ? ' shown' : ''}` : null}</span>
        </div>

        <div className="@container -mx-3 max-md:-mx-2">
          <table aria-label="Groups" className="w-full table-fixed border-separate border-spacing-0 text-[13.5px]">
            <thead>
              <tr>
                <ColumnHeader>Group</ColumnHeader>
                <ColumnHeader className={SIZE}>Size</ColumnHeader>
                <ColumnHeader className={AGENTS.cell}>Agents</ColumnHeader>
                {showUsed ? <ColumnHeader className={USED.cell}>Last used</ColumnHeader> : null}
              </tr>
            </thead>
            <tbody>
              {!all && !failed ? Array.from({ length: 5 }, (_, index) => (
                <tr key={index}><td colSpan={4} className="h-12 px-3 max-md:px-2"><Skeleton className="h-5" /></td></tr>
              )) : rows.map(row => (
                <Row
                  key={row.group.group_id}
                  row={row}
                  now={usage.dataUpdatedAt}
                  showUsed={showUsed}
                  selected={row.group.group_id === open}
                  onQuickview={() => {
                    // Notifications would lie under or over this pane.
                    useNotificationsStore.getState().setOpen(false)
                    setOpen(row.group.group_id)
                    // An open pane takes the focus; after an arrow, the arrow keeps it.
                    sidePane.current?.focus()
                  }}
                />
              ))}
            </tbody>
          </table>
        </div>

        {failed ? <LoadError onRetry={() => { void retry() }}>Groups couldn&apos;t load.</LoadError> : null}
        {all && !rows.length ? (
          <div className="flex flex-col items-start gap-2.5 py-11 text-[13.5px] text-muted-foreground">
            {all.length ? (
              <>No groups match.<Button variant="link" className="h-auto px-0 font-normal max-md:min-h-11" onClick={clear}>Clear search</Button></>
            ) : (
              <>No groups yet.<Button variant="secondary" size="console" onClick={add}>Create group</Button></>
            )}
          </div>
        ) : null}
      </div>

      {shown ? (
        <GroupPane
          ref={sidePane}
          row={shown}
          rows={rows}
          onOpen={setOpen}
          returnFocus={() => (document.getElementById(rowId(shown.group.group_id)) ?? search())?.focus()}
        />
      ) : null}
      {adding ? (
        <GroupWindow
          // The window goes with this page.
          onSaved={group => router.push(routes.group(group.group_id))}
          onClose={() => setAdding(false)}
          returnFocus={() => addButton.current?.focus()}
        />
      ) : null}
    </div>
  )
}
