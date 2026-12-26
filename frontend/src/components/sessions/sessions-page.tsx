'use client'

import { useEffect, useMemo, useRef, useState, type MouseEvent } from 'react'
import { Loader2 } from 'lucide-react'
import { DataRow, SortHeader } from '@/components/data-table'
import { FilterBox, FilterChip, SearchBox } from '@/components/filter-box'
import { PageHeader } from '@/components/page-header'
import { SidePane } from '@/components/side-pane'
import { StatusIndicator } from '@/components/status-indicator'
import { Button } from '@/components/ui/button'
import { Skeleton } from '@/components/ui/skeleton'
import { useClients } from '@/hooks/useClients'
import { useNetworks } from '@/hooks/useNetworks'
import { useRules } from '@/hooks/useRules'
import { useSessionList } from '@/hooks/useSessions'
import { useSessionListUrlState } from '@/hooks/useSessionListUrlState'
import type { SessionSummary } from '@/lib/api/session'
import { useUser } from '@/lib/auth'
import { routes } from '@/lib/routes'
import { NO_TOKEN_CLIENT_ID } from '@/lib/session-conversation'
import { formatAgo, sessionClientLabel, sessionClientName } from '@/lib/session-format'
import {
  DEFAULT_SESSION_LIST_STATE,
  SESSION_LIST_QUERY_STORAGE_KEY,
  applySessionListState,
  hasActiveFilters,
  hasBackendFilters,
  hasLocalFilters,
  naturalDir,
  rangeStart,
  sessionName,
  sessionStatusOf,
  type SessionSortField,
  type SessionTimeRange,
} from '@/lib/session-list-state'
import { SESSION_STATUS, type SessionStatus } from '@/lib/status'
import { cn } from '@/lib/utils'
import { useNotificationsStore } from '@/stores/notifications-store'
import { MessageDots, messageCount } from './message-dots'
import { SessionPane } from './session-pane'

const PAGE = 100
const STATUSES = Object.entries(SESSION_STATUS).map(([value, { label }]) => ({ value: value as SessionStatus, label }))
const CREATED: { value: SessionTimeRange; label: string }[] = [
  { value: 'today', label: 'Today' }, { value: '7d', label: 'Last 7 days' }, { value: '30d', label: 'Last 30 days' },
]
const ACTIVE = { today: 'Active today', '7d': 'Active in the last 7 days', '30d': 'Active in the last 30 days' }
const SORTS: { value: SessionSortField; label: string }[] = [
  { value: 'updated', label: 'Last activity' }, { value: 'created', label: 'Created' }, { value: 'name', label: 'Name' },
  { value: 'client', label: 'Client' }, { value: 'status', label: 'Status' }, { value: 'messages', label: 'Messages sent' },
]

// Columns go by the table's width, not the window's: the menu takes part of the
// window. The name takes what the fixed columns leave, at least 150px, and gets
// the value of each column that has no room as a line below it.
const CLIENT = { cell: 'hidden w-[18%] @min-[864px]:table-cell', note: '@min-[864px]:hidden' }
const TIME = { cell: 'hidden w-[138px] @min-[704px]:table-cell', note: '@min-[704px]:hidden' }
// As the last column it is wider, so that Quickview does not cover the dots.
const DOTS = { cell: 'hidden w-[262px] @min-[632px]:table-cell @min-[704px]:w-[196px]', note: '@min-[632px]:hidden' }
const STATUS = 'w-[146px] @min-[632px]:w-[196px]'

const byLabel = (a: { label: string }, b: { label: string }) => a.label.localeCompare(b.label, 'en')

/** The client, and without a token the name the program gave itself. */
function clientText(session: SessionSummary): string {
  const label = session.client.client_id === NO_TOKEN_CLIENT_ID ? sessionClientLabel(session) : null
  return label ? `${sessionClientName(session)} “${label}”` : sessionClientName(session)
}

const rowId = (sessionId: string) => `session-${sessionId}`

function SessionRow({ session, now, selected, onQuickview }: { session: SessionSummary; now: number; selected: boolean; onQuickview: () => void }) {
  const client = clientText(session)
  const ago = <time dateTime={session.last_activity_at}>{formatAgo(session.last_activity_at, now)}</time>
  return (
    <DataRow
      id={rowId(session.session_id)}
      selected={selected}
      onQuickview={onQuickview}
      href={routes.session(session.session_id)}
      name={sessionName(session)}
      note={(
        <span className={cn('block truncate text-xs', CLIENT.note)}>
          {client}
          <span className={TIME.note}>{' · '}{ago}</span>
          <span className={DOTS.note}>{` · ${messageCount(session.total_steps)}`}</span>
        </span>
      )}
    >
      <td className={cn('max-w-0 truncate', CLIENT.cell)}>{client}</td>
      <td className="whitespace-nowrap"><StatusIndicator view={SESSION_STATUS[sessionStatusOf(session)]} className="gap-[7px] align-middle text-[13px] max-md:text-[12.5px]" /></td>
      <td className={cn('whitespace-nowrap', DOTS.cell)}><MessageDots session={session} /></td>
      <td className={cn('truncate', TIME.cell)}>{ago}</td>
    </DataRow>
  )
}

export function SessionsPage() {
  const { user, isLoaded, isSignedIn } = useUser()
  const signedIn = Boolean(isLoaded && isSignedIn && user?.id)
  const [state, update, urlQuery] = useSessionListUrlState()
  const activeSince = rangeStart(state.updated)
  const list = useSessionList({
    userId: user?.id ?? '',
    enabled: signedIn,
    filters: {
      clientIds: state.client,
      agentId: state.agent || undefined,
      ruleId: state.rule || undefined,
      activeSince: activeSince === null ? undefined : new Date(activeSince).toISOString(),
    },
  })
  const loaded = list.sessions
  const rows = useMemo(() => applySessionListState(loaded, state), [loaded, state])
  const ownerClients = useClients(signedIn).data?.clients
  const { directory } = useNetworks()
  const rules = useRules().data?.rules

  const clients = useMemo(() => {
    const names = new Map([[NO_TOKEN_CLIENT_ID, 'No token']])
    for (const client of ownerClients ?? []) names.set(client.client_id, sessionClientName({ client }))
    for (const id of state.client) {
      if (names.has(id)) continue
      const known = loaded.find(session => session.client.client_id === id)
      names.set(id, known ? sessionClientName(known) : id)
    }
    return [...names].map(([value, label]) => ({ value, label })).sort(byLabel)
  }, [ownerClients, loaded, state.client])

  const agentName = (id: string) => directory.find(agent => agent.id === id)?.name
    ?? loaded.flatMap(session => session.agents).find(agent => agent.agent_id === id)?.name ?? id
  const agents = directory.map(agent => ({ value: agent.id, label: agent.name })).sort(byLabel)
  if (state.agent && !agents.some(agent => agent.value === state.agent)) agents.push({ value: state.agent, label: agentName(state.agent) })

  const rule = rules?.find(({ rule_id: id }) => id === state.rule)
  const ruleText = !rules ? 'One rule' : !rule ? 'A deleted rule'
    : rule.agent_id === null ? 'Rule for every other agent' : `Rule for ${agentName(rule.agent_id)}`

  // A session's back link returns to this exact view.
  useEffect(() => {
    try {
      window.sessionStorage.setItem(SESSION_LIST_QUERY_STORAGE_KEY, urlQuery)
    } catch {
      // Storage can be unavailable; the back link then opens the plain list.
    }
  }, [urlQuery])

  const bar = useRef<HTMLDivElement>(null)
  // The button that did it goes away, so the keyboard goes on from the search box.
  // Not after a tap (`detail` is 0 for a key), which would open a phone's keyboard.
  const remove = (event: MouseEvent, patch: Parameters<typeof update>[0]) => {
    update(patch)
    if (event.detail === 0) bar.current?.querySelector('input')?.focus()
  }
  const clear = (event: MouseEvent) => remove(event, { ...DEFAULT_SESSION_LIST_STATE, sort: state.sort, dir: state.dir })
  const sortBy = (field: SessionSortField) => update({ sort: field, dir: naturalDir(field) })
  const sortHeader = {
    sort: state,
    onSort: (field: SessionSortField) => field === state.sort ? update({ sort: field, dir: state.dir === 'asc' ? 'desc' : 'asc' }) : sortBy(field),
  }

  // What the side pane shows. Its title stays when the session leaves the list.
  const [pane, setPane] = useState<{ id: string; title: string } | null>(null)
  const at = pane ? rows.findIndex(session => session.session_id === pane.id) : -1
  const sidePane = useRef<HTMLDivElement>(null)
  const setNotificationsOpen = useNotificationsStore(state => state.setOpen)
  const quickview = (session: SessionSummary) => {
    // It would lie under or over this pane.
    setNotificationsOpen(false)
    setPane({ id: session.session_id, title: sessionName(session) })
  }

  const filteredHere = hasLocalFilters(state)
  const more = list.hasNextPage ? Math.min(PAGE, list.total - loaded.length) : 0
  // Whether the browser's filters and order leave out what is not loaded.
  const partial = more > 0 && (filteredHere || state.sort !== 'updated' || state.dir !== 'desc')
  const shown = filteredHere || partial
  const count = shown ? rows.length : list.total

  return (
    <div className="flex flex-col gap-6 px-8 pt-[30px] pb-12 max-md:px-3.5 max-md:pt-5">
      <PageHeader title="Sessions" description="What your clients and agents sent to each other." />
      <div className="flex flex-col gap-3">
        <div ref={bar} className="flex flex-wrap items-center gap-2">
          <SearchBox label="Search sessions" value={state.q} onChange={q => update({ q })} />
          <FilterBox label="Status" value={state.status} options={STATUSES} onChange={status => update({ status })} anyLabel="All" />
          <FilterBox label="Client" value={state.client} options={clients} onChange={client => update({ client })} anyLabel="All" />
          <FilterBox label="Agent" value={state.agent ? [state.agent] : []} options={agents} onChange={([agent = '']) => update({ agent })} anyLabel="All" />
          <FilterBox label="Created" value={state.created === 'any' ? [] : [state.created]} options={CREATED} onChange={([created = 'any']) => update({ created })} anyLabel="Any time" />
          <FilterBox label="Sort" value={[state.sort]} options={SORTS} onChange={([field]) => sortBy(field)} />
          {state.rule ? <FilterChip onRemove={event => remove(event, { rule: '' })}>{ruleText}</FilterChip> : null}
          {state.updated !== 'any' ? <FilterChip onRemove={event => remove(event, { updated: 'any' })}>{ACTIVE[state.updated]}</FilterChip> : null}
          {hasActiveFilters(state) ? <Button variant="link" className="h-auto px-0 font-normal max-md:min-h-11" onClick={clear}>Clear</Button> : null}
          <span role="status" className="sr-only">{list.data ? `${count} ${count === 1 ? 'session' : 'sessions'}${shown ? ' shown' : ''}` : null}</span>
        </div>

        <div className="@container -mx-3 max-md:-mx-2">
          <table aria-label="Sessions" className="w-full table-fixed border-separate border-spacing-0 text-[13.5px]">
            <thead>
              <tr>
                <SortHeader label="Session" field="name" {...sortHeader} />
                <SortHeader label="Client" field="client" {...sortHeader} className={CLIENT.cell} />
                <SortHeader label="Status" field="status" {...sortHeader} className={STATUS} />
                <SortHeader label="Messages sent" field="messages" {...sortHeader} className={DOTS.cell} />
                <SortHeader label="Last activity" field="updated" {...sortHeader} className={TIME.cell} />
              </tr>
            </thead>
            <tbody>
              {list.isPending ? Array.from({ length: 5 }, (_, index) => (
                <tr key={index}><td colSpan={5} className="h-12 px-3 max-md:px-2"><Skeleton className="h-5" /></td></tr>
              )) : rows.map(session => (
                <SessionRow
                  key={session.session_id}
                  session={session}
                  now={list.dataUpdatedAt}
                  selected={session.session_id === pane?.id}
                  onQuickview={() => {
                    quickview(session)
                    // An open pane takes the focus; after an arrow, the arrow keeps it.
                    sidePane.current?.focus()
                  }}
                />
              ))}
            </tbody>
          </table>
        </div>

        {list.isError && !list.data ? (
          <p role="alert" className="flex flex-wrap items-center gap-3 py-8 text-[13.5px]">
            Sessions couldn&apos;t load.
            <Button variant="secondary" size="console" onClick={() => { void list.refetch() }}>Retry</Button>
          </p>
        ) : null}
        {list.data && !rows.length ? (
          <div className="flex flex-col items-start gap-2.5 py-11 text-[13.5px] text-muted-foreground">
            {!loaded.length && !hasBackendFilters(state) ? 'No sessions yet. They show up here when a client sends its first message.' : (
              <>
                {partial ? `No match in the ${loaded.length} sessions loaded so far.` : 'No sessions match.'}
                <Button variant="link" className="h-auto px-0 font-normal max-md:min-h-11" onClick={clear}>Clear search and filters</Button>
              </>
            )}
          </div>
        ) : null}
        {list.isFetchNextPageError ? <p role="alert" className="text-[13px] text-status-error">Older sessions couldn&apos;t load. Try again.</p> : null}
        {partial && rows.length ? (
          <p className="text-[13px] text-muted-foreground">{`Search, status, created date and order cover only the ${loaded.length} sessions loaded so far.`}</p>
        ) : null}
        {more > 0 ? (
          // `aria-disabled` and not `disabled`, which drops the keyboard focus.
          <Button
            variant="secondary"
            size="console"
            className="w-fit aria-disabled:cursor-not-allowed aria-disabled:opacity-50"
            aria-disabled={list.isFetchingNextPage}
            onClick={() => { if (!list.isFetchingNextPage) void list.showMore() }}
          >
            {list.isFetchingNextPage ? <Loader2 className="animate-spin" aria-hidden="true" /> : null}
            {partial ? 'Load older sessions' : `Show ${more} more`}
          </Button>
        ) : null}
      </div>
      {pane ? (
        <SidePane
          ref={sidePane}
          kind="Session"
          id={pane.id}
          title={pane.title}
          openHref={routes.session(pane.id)}
          position={at < 0 ? undefined : `${at + 1} of ${rows.length}`}
          onPrevious={at > 0 ? () => quickview(rows[at - 1]) : undefined}
          onNext={at >= 0 && at < rows.length - 1 ? () => quickview(rows[at + 1]) : undefined}
          onClose={() => setPane(null)}
          returnFocus={() => (document.getElementById(rowId(pane.id)) ?? bar.current?.querySelector('input'))?.focus()}
        >
          <SessionPane sessionId={pane.id} />
        </SidePane>
      ) : null}
    </div>
  )
}
