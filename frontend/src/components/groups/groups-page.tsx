'use client'

import { useCallback, useMemo, useRef, useState, type MouseEvent } from 'react'
import { useRouter } from 'next/navigation'
import { List, Network, Plus } from 'lucide-react'
import { AgentPane, NOT_USED } from '@/components/agents/agent-pane'
import { ColumnHeader, DataRow } from '@/components/data-table'
import { SearchBox } from '@/components/filter-box'
import { LoadError } from '@/components/load-error'
import { PageHeader } from '@/components/page-header'
import { Button } from '@/components/ui/button'
import { SegmentedControl } from '@/components/ui/segmented-control'
import { Skeleton } from '@/components/ui/skeleton'
import { useGroupRows } from '@/hooks/useGroupRows'
import { useUrlState } from '@/hooks/useUrlState'
import { byName } from '@/lib/agent-list-state'
import { groupSize, memberName, searchGroups, type GroupRow } from '@/lib/group-rows'
import { routes } from '@/lib/routes'
import { formatAgo } from '@/lib/session-format'
import { cn } from '@/lib/utils'
import { useNotificationsStore } from '@/stores/notifications-store'
import { GroupPane } from './group-pane'
import { GroupWindow } from './group-windows'
import { ballId, GroupsMap, type MapItem } from './groups-map'

type View = 'list' | 'map'
const VIEWS = [{ value: 'list', label: 'List', icon: List }, { value: 'map', label: 'Map', icon: Network }] as const

const parseState = (params: URLSearchParams) => ({ q: params.get('q') ?? '', view: (params.get('view') === 'map' ? 'map' : 'list') as View })
const serializeState = ({ q, view }: ReturnType<typeof parseState>) => new URLSearchParams([...(q ? [['q', q]] : []), ...(view === 'map' ? [['view', view]] : [])]).toString()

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

/** The sets of agents that a client or a chat can use, as a list or as a map. */
export function GroupsPage() {
  const router = useRouter()
  const [{ q, view }, update] = useUrlState(parseState, serializeState)
  const { rows: all, agents, failed, retry, usage } = useGroupRows()
  const isMap = view === 'map'
  // The map shows every group.
  const rows = useMemo(() => (isMap ? all ?? [] : searchGroups(all ?? [], q)), [all, isMap, q])
  const agentRows = useMemo(() => agents?.toSorted(byName) ?? [], [agents])
  const showUsed = Boolean(usage.data) || !usage.isError

  const [open, setOpen] = useState<MapItem | null>(null)
  // However the view changes, by the switch, a link or Back, its pane closes.
  const [openIn, setOpenIn] = useState(view)
  if (openIn !== view) {
    setOpenIn(view)
    setOpen(null)
  }
  const sidePane = useRef<HTMLDivElement>(null)
  /** From the list or the map; the arrows of a pane keep the focus. */
  const openItem = useCallback((item: MapItem | null) => {
    setOpen(item)
    if (!item) return
    // Notifications would lie under or over this pane.
    useNotificationsStore.getState().setOpen(false)
    // A pane that opens takes the focus itself.
    sidePane.current?.focus()
  }, [])
  // A group that left the list keeps its pane while Hybro still has it.
  const group = open?.kind === 'group' ? all?.find(row => row.group.group_id === open.id) : undefined
  const agent = open?.kind === 'agent' ? agentRows.find(row => row.agent.agent_id === open.id) : undefined
  /** Gets the focus when the pane of `item` closes: nothing when another pane has it. */
  const backTo = (item: MapItem) => {
    if (sidePane.current) return null
    return document.getElementById(isMap ? ballId(item) : rowId(item.id)) ?? (isMap ? lost() : search() ?? lost())
  }
  const bar = useRef<HTMLDivElement>(null)
  const search = () => bar.current?.querySelector('input')
  /** Without a search box the switch gets a focus that is nowhere. */
  const lost = () => (document.activeElement === document.body ? bar.current?.querySelector<HTMLElement>('[aria-checked="true"]') : null)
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
    <div className={cn('flex flex-col gap-6 px-8 pt-[30px] max-md:px-3.5 max-md:pt-5', isMap ? 'min-h-[calc(100dvh-var(--topbar-height)-var(--cookie-banner-height,0px))] pb-[22px]' : 'pb-12')}>
      <PageHeader
        title="Groups"
        description="Sets of agents. A client or a chat can use a whole group."
        action={<Button ref={addButton} size="console" onClick={add}><Plus aria-hidden="true" />Create group</Button>}
      />
      <div className="flex grow flex-col gap-3">
        <div ref={bar} className="flex flex-wrap items-center gap-2">
          {isMap ? null : <SearchBox label="Search groups" value={q} onChange={value => update({ q: value })} />}
          <span role="status" className="sr-only">{all ? `${rows.length} ${rows.length === 1 ? 'group' : 'groups'}${!isMap && q.trim() ? ' shown' : ''}` : null}</span>
          <SegmentedControl
            label="View"
            value={view}
            options={VIEWS}
            onValueChange={value => update({ view: value })}
            className="ml-auto"
          />
        </div>

        {!isMap ? (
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
                    selected={row === group}
                    onQuickview={() => openItem({ kind: 'group', id: row.group.group_id })}
                  />
                ))}
              </tbody>
            </table>
          </div>
        ) : all ? (
          <GroupsMap groups={all} agents={agentRows} selected={group || agent ? open : null} onSelect={openItem} sidePane={sidePane} />
        ) : failed ? null : <Skeleton role="status" aria-label="Loading the map" className="min-h-[380px] grow rounded-xl" />}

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

      {group ? (
        <GroupPane
          ref={sidePane}
          row={group}
          rows={rows}
          onOpen={id => setOpen(id === null ? null : { kind: 'group', id })}
          returnFocus={() => backTo({ kind: 'group', id: group.group.group_id })?.focus()}
        />
      ) : agent ? (
        <AgentPane
          ref={sidePane}
          row={agent}
          rows={agentRows}
          now={usage.dataUpdatedAt}
          onOpen={id => setOpen(id === null ? null : { kind: 'agent', id })}
          focusFallback={() => backTo({ kind: 'agent', id: agent.agent.agent_id })}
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
