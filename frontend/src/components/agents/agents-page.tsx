'use client'

import { useMemo, useRef, useState, type MouseEvent } from 'react'
import { Plus } from 'lucide-react'
import { ColumnHeader, DataRow, SortHeader } from '@/components/data-table'
import { FilterBox, SearchBox } from '@/components/filter-box'
import { LoadError } from '@/components/load-error'
import { PageHeader } from '@/components/page-header'
import { StatusIndicator } from '@/components/status-indicator'
import { Button } from '@/components/ui/button'
import { Skeleton } from '@/components/ui/skeleton'
import { useAgentRows } from '@/hooks/useAgentRows'
import { useUrlState } from '@/hooks/useUrlState'
import {
  AGENT_ORIGIN, AGENT_STATUS, agentName, agentStatusKey, applyAgentListState, DEFAULT_AGENT_LIST_STATE, naturalAgentDir, parseAgentListState,
  serializeAgentListState, type AgentRow, type AgentSortField, type AgentStatusKey,
} from '@/lib/agent-list-state'
import { routes } from '@/lib/routes'
import { formatAgo } from '@/lib/session-format'
import type { Agent } from '@/lib/types/agent'
import { cn } from '@/lib/utils'
import { useNotificationsStore } from '@/stores/notifications-store'
import { AddAgentDialog } from './add-agent-dialog'
import { AgentAvatar } from './agent-avatar'
import { AgentPane, agentRowId, NOT_USED } from './agent-pane'

const STATUSES = Object.entries(AGENT_STATUS).map(([value, { label }]) => ({ value: value as AgentStatusKey, label }))
const ORIGINS = Object.entries(AGENT_ORIGIN).map(([value, label]) => ({ value: value as Agent['source'], label }))
const SORTS: { value: AgentSortField; label: string }[] = [
  { value: 'name', label: 'Name' }, { value: 'status', label: 'Status' }, { value: 'origin', label: 'Origin' }, { value: 'used', label: 'Last used' },
]

// As in the sessions table: columns go by the table's width, and one without
// room is in the line below the name.
const GROUPS = { cell: 'hidden w-[118px] @min-[1010px]:table-cell', note: '@min-[1010px]:hidden' }
const ORIGIN = { cell: 'hidden w-[136px] @min-[880px]:table-cell', note: '@min-[880px]:hidden' }
const DOES = { cell: 'hidden @min-[740px]:table-cell', note: '@min-[740px]:hidden' }
const USED = { cell: 'hidden w-[166px] @min-[560px]:table-cell', note: '@min-[560px]:hidden' }
const NAME = '@min-[740px]:w-[212px] @min-[1010px]:w-[20%]'
const STATUS = 'w-[168px] @min-[560px]:w-[176px]'

function Row({ row, now, showUsed, selected, onQuickview }: { row: AgentRow; now: number; showUsed: boolean; selected: boolean; onQuickview: () => void }) {
  const { agent, groups, usage } = row
  const names = groups?.map(group => group.name).join(', ')
  const used = usage ? <time dateTime={usage.last_session_at}>{formatAgo(usage.last_session_at, now)}</time> : usage === null ? NOT_USED : null
  return (
    <DataRow
      id={agentRowId(agent.agent_id)}
      selected={selected}
      onQuickview={onQuickview}
      href={routes.agent(agent.agent_id)}
      name={agentName(agent)}
      icon={<AgentAvatar agentId={agent.agent_id} icon={agent.icon_url} />}
      note={(
        <span className={cn('block truncate text-xs', names ? GROUPS.note : ORIGIN.note)}>
          {names}
          <span className={ORIGIN.note}>{names ? ' · ' : null}{AGENT_ORIGIN[agent.source]}</span>
          {used ? <span className={USED.note}>{' · '}{used}</span> : null}
          {agent.description ? <span className={DOES.note}>{` · ${agent.description}`}</span> : null}
        </span>
      )}
    >
      <td className={cn('max-w-0 truncate', DOES.cell)}>{agent.description}</td>
      {groups ? <td className={cn('max-w-0 truncate', GROUPS.cell)}>{names || 'None'}</td> : null}
      <td className="whitespace-nowrap"><StatusIndicator view={AGENT_STATUS[agentStatusKey(agent)]} className="gap-[7px] align-middle text-[13px] max-md:text-[12.5px]" /></td>
      <td className={cn('truncate', ORIGIN.cell)}>{AGENT_ORIGIN[agent.source]}</td>
      {showUsed ? <td className={cn('truncate', USED.cell)}>{used}</td> : null}
    </DataRow>
  )
}

export function AgentsPage() {
  const [asked, update] = useUrlState(parseAgentListState, serializeAgentListState)
  const { rows: all, groups, failed, retry, usage } = useAgentRows()
  // A group filters only once it is known to be there.
  const group = groups?.some(({ group_id: id }) => id === asked.group) ? asked.group : ''
  const state = useMemo(() => ({ ...asked, group }), [asked, group])
  const rows = useMemo(() => applyAgentListState(all ?? [], state), [all, state])
  const showUsed = Boolean(usage.data) || !usage.isError

  const [open, setOpen] = useState<string | null>(null)
  // An agent that left the list keeps its pane while Hybro still has it.
  const shown = open === null ? undefined : all?.find(({ agent }) => agent.agent_id === open)
  const sidePane = useRef<HTMLDivElement>(null)
  const bar = useRef<HTMLDivElement>(null)
  const addButton = useRef<HTMLButtonElement>(null)
  const search = () => bar.current?.querySelector('input')

  const filtered = Boolean(state.q.trim() || state.status || state.group || state.origin)
  const clear = (event: MouseEvent) => {
    update({ ...DEFAULT_AGENT_LIST_STATE, sort: state.sort, dir: state.dir })
    // The button goes away, so the keyboard goes on from the search box. Not after
    // a tap (`detail` is 0 for a key), which would open a phone's keyboard.
    if (event.detail === 0) search()?.focus()
  }
  const sortBy = (field: AgentSortField) => update({ sort: field, dir: naturalAgentDir(field) })
  const sort = {
    sort: state,
    onSort: (field: AgentSortField) => field === state.sort ? update({ dir: state.dir === 'asc' ? 'desc' : 'asc' }) : sortBy(field),
  }
  const add = () => update({ add: true })

  return (
    <div className="flex flex-col gap-6 px-8 pt-[30px] pb-12 max-md:px-3.5 max-md:pt-5">
      <PageHeader
        title="Agents"
        description="The agents your clients can send work to."
        action={<Button ref={addButton} size="console" onClick={add}><Plus aria-hidden="true" />Add agent</Button>}
      />
      <div className="flex flex-col gap-3">
        <div ref={bar} className="flex flex-wrap items-center gap-2">
          <SearchBox label="Search agents" value={state.q} onChange={q => update({ q })} />
          <FilterBox label="Status" value={state.status ? [state.status] : []} options={STATUSES} onChange={([status]) => update({ status: status ?? '' })} anyLabel="All" />
          {groups ? (
            <FilterBox
              label="Group"
              value={state.group ? [state.group] : []}
              options={groups.map(({ group_id: value, name: label }) => ({ value, label }))}
              onChange={([value = '']) => update({ group: value })}
              anyLabel="All"
            />
          ) : null}
          <FilterBox label="Origin" value={state.origin ? [state.origin] : []} options={ORIGINS} onChange={([origin]) => update({ origin: origin ?? '' })} anyLabel="All" />
          <FilterBox label="Sort" value={[state.sort]} options={SORTS} onChange={([field]) => sortBy(field)} />
          {filtered ? <Button variant="link" className="h-auto px-0 font-normal max-md:min-h-11" onClick={clear}>Clear</Button> : null}
          <span role="status" className="sr-only">{all ? `${rows.length} ${rows.length === 1 ? 'agent' : 'agents'}${filtered ? ' shown' : ''}` : null}</span>
        </div>

        <div className="@container -mx-3 max-md:-mx-2">
          <table aria-label="Agents" className="w-full table-fixed border-separate border-spacing-0 text-[13.5px]">
            <thead>
              <tr>
                <SortHeader label="Agent" field="name" className={NAME} {...sort} />
                <ColumnHeader className={DOES.cell}>What it does</ColumnHeader>
                {groups ? <ColumnHeader className={GROUPS.cell}>Groups</ColumnHeader> : null}
                <SortHeader label="Status" field="status" className={STATUS} {...sort} />
                <SortHeader label="Origin" field="origin" className={ORIGIN.cell} {...sort} />
                {showUsed ? <SortHeader label="Last used" field="used" className={USED.cell} {...sort} /> : null}
              </tr>
            </thead>
            <tbody>
              {!all && !failed ? Array.from({ length: 5 }, (_, index) => (
                <tr key={index}><td colSpan={6} className="h-12 px-3 max-md:px-2"><Skeleton className="h-5" /></td></tr>
              )) : rows.map(row => (
                <Row
                  key={row.agent.agent_id}
                  row={row}
                  now={usage.dataUpdatedAt}
                  showUsed={showUsed}
                  selected={row.agent.agent_id === open}
                  onQuickview={() => {
                    // Notifications would lie under or over this pane.
                    useNotificationsStore.getState().setOpen(false)
                    setOpen(row.agent.agent_id)
                    // An open pane takes the focus; after an arrow, the arrow keeps it.
                    sidePane.current?.focus()
                  }}
                />
              ))}
            </tbody>
          </table>
        </div>

        {failed ? <LoadError onRetry={() => { void retry() }}>Agents couldn&apos;t load.</LoadError> : null}
        {all && !rows.length ? (
          <div className="flex flex-col items-start gap-2.5 py-11 text-[13.5px] text-muted-foreground">
            {all.length ? (
              <>No agents match.<Button variant="link" className="h-auto px-0 font-normal max-md:min-h-11" onClick={clear}>Clear search and filters</Button></>
            ) : (
              <>No agents yet.<Button variant="secondary" size="console" onClick={add}>Add agent</Button></>
            )}
          </div>
        ) : null}
      </div>

      {shown ? (
        <AgentPane ref={sidePane} row={shown} rows={rows} now={usage.dataUpdatedAt} onOpen={setOpen} focusFallback={search} />
      ) : null}
      {state.add ? <AddAgentDialog onClose={() => update({ add: false })} returnFocus={() => addButton.current?.focus()} /> : null}
    </div>
  )
}
