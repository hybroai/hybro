'use client'

import { useEffect, useMemo, useRef, useState, type MouseEvent } from 'react'
import { ShieldAlert } from 'lucide-react'
import { REQUIREMENT_SWITCH_ID, RequirementSwitch } from '@/components/connect/token-requirement'
import { ColumnHeader, DataRow, SortHeader } from '@/components/data-table'
import { FilterBox, SearchBox } from '@/components/filter-box'
import { LoadError } from '@/components/load-error'
import { PageHeader } from '@/components/page-header'
import { StatusIndicator } from '@/components/status-indicator'
import { Button } from '@/components/ui/button'
import { Skeleton } from '@/components/ui/skeleton'
import { useClients, useTokenRequirement } from '@/hooks/useClients'
import { useSessionUsage } from '@/hooks/useSessionUsage'
import { useUrlState } from '@/hooks/useUrlState'
import type { ClientView } from '@/lib/api/clients'
import { routes } from '@/lib/routes'
import { formatAgo } from '@/lib/session-format'
import { CLIENT_STATUS, clientStatus, type ClientStatus } from '@/lib/status'
import { cn } from '@/lib/utils'
import { useNotificationsStore } from '@/stores/notifications-store'
import { clientCreated, clientFigures, clientName, ClientVia, clientVia } from './client-details'
import { ClientPane, clientRowId } from './client-pane'
import { CreateClient, RequirementWindow } from './client-windows'

type SortField = 'used' | 'name' | 'status' | 'sessions' | 'created'
interface ListState {
  q: string
  status: ClientStatus | ''
  sort: SortField
  dir: 'asc' | 'desc'
}
/** A client with its number of sessions, unknown until the figures are there. */
type Row = ClientView & { sessions?: number }

const STATUSES = Object.entries(CLIENT_STATUS).map(([value, { label }]) => ({ value: value as ClientStatus, label }))
const SORTS: { value: SortField; label: string }[] = [
  { value: 'used', label: 'Last used' }, { value: 'name', label: 'Name' }, { value: 'status', label: 'Status' },
  { value: 'sessions', label: 'Sessions' }, { value: 'created', label: 'Created' },
]

// As in the sessions table: columns go by the table's width, and one without
// room is in the line below the name.
const CREATED = { cell: 'hidden w-[12%] @min-[960px]:table-cell', note: '@min-[960px]:hidden' }
const VIA = { cell: 'hidden w-[17%] @min-[832px]:table-cell', note: '@min-[832px]:hidden' }
const SESSIONS = { cell: 'hidden w-[100px] @min-[704px]:table-cell @min-[960px]:w-[11%]', note: '@min-[704px]:hidden' }
const USED = { cell: 'hidden w-[112px] @min-[560px]:table-cell @min-[960px]:w-[13%]', note: '@min-[560px]:hidden' }
const COLUMNS: { label: string; field?: SortField; className?: string }[] = [
  { label: 'Client', field: 'name' },
  { label: 'Status', field: 'status', className: 'w-[156px] @min-[960px]:w-[19%]' },
  { label: 'Last used through', className: VIA.cell },
  { label: 'Sessions', field: 'sessions', className: SESSIONS.cell },
  { label: 'Last used', field: 'used', className: USED.cell },
  { label: 'Created', field: 'created', className: CREATED.cell },
]

const naturalDir = (field: SortField) => (field === 'name' || field === 'status' ? 'asc' : 'desc')
const rank = (client: Row) => STATUSES.findIndex(({ value }) => value === clientStatus(client))
const byName = (a: Row, b: Row) => clientName(a).localeCompare(clientName(b), 'en')
const time = (value: string | null) => (value ? new Date(value).getTime() : 0)
const ORDER: Record<SortField, (a: Row, b: Row) => number> = {
  name: byName,
  status: (a, b) => rank(a) - rank(b),
  sessions: (a, b) => (a.sessions ?? 0) - (b.sessions ?? 0),
  used: (a, b) => time(a.last_used_at) - time(b.last_used_at),
  created: (a, b) => time(a.created_at) - time(b.created_at),
}

function applyListState(rows: Row[], { q, status, sort, dir }: ListState): Row[] {
  const text = q.trim().toLowerCase()
  const found = rows.filter(row => (!status || clientStatus(row) === status)
    && (clientName(row).toLowerCase().includes(text) || clientVia(row)?.toLowerCase().includes(text)))
  return found.sort((a, b) => {
    // Never used comes last both ways.
    const never = sort === 'used' ? Number(!a.last_used_at) - Number(!b.last_used_at) : 0
    return never || (dir === 'asc' ? 1 : -1) * ORDER[sort](a, b) || byName(a, b)
  })
}

function ClientRow({ client, now, selected, onQuickview }: { client: Row; now: number; selected: boolean; onQuickview: () => void }) {
  const { sessions, last_used_at: lastUsed } = client
  const used = lastUsed ? <time dateTime={lastUsed}>{formatAgo(lastUsed, now)}</time> : 'Never'
  const created = clientCreated(client, now)
  return (
    <DataRow
      id={clientRowId(client.client_id)}
      selected={selected}
      onQuickview={onQuickview}
      href={routes.client(client.client_id)}
      name={clientName(client)}
      note={(
        <span className={cn('block truncate text-xs', CREATED.note)}>
          <span className={USED.note}>{lastUsed ? used : 'Never used'}{' · '}</span>
          {sessions === undefined ? null : <span className={SESSIONS.note}>{`${sessions} ${sessions === 1 ? 'session' : 'sessions'} · `}</span>}
          {clientVia(client) ? <span className={VIA.note}>{clientVia(client)}{' · '}</span> : null}
          {`Created ${created.replace(/^[TW]/, letter => letter.toLowerCase())}`}
        </span>
      )}
    >
      <td className="whitespace-nowrap"><StatusIndicator view={CLIENT_STATUS[clientStatus(client)]} className="gap-[7px] align-middle text-[13px] max-md:text-[12.5px]" /></td>
      <td className={cn('truncate', VIA.cell)}><ClientVia client={client} /></td>
      <td className={cn('truncate', SESSIONS.cell)}>{sessions}</td>
      <td className={cn('truncate', USED.cell)}>{used}</td>
      <td className={cn('truncate', CREATED.cell)}>{created}</td>
    </DataRow>
  )
}

const parseAddress = (params: URLSearchParams) => ({ add: params.get('add') === '1' })
const writeAddress = ({ add }: { add: boolean }) => (add ? 'add=1' : '')

/** The clients that send work, and whether they need a token. */
export function ClientsPage() {
  // Read often, so that "Not connected yet" changes while the owner looks.
  const { data, dataUpdatedAt: now, isError, isPending, refetch } = useClients(true, 15_000)
  const usage = useSessionUsage()
  const requirement = useTokenRequirement().data
  const [state, setState] = useState<ListState>({ q: '', status: '', sort: 'used', dir: 'desc' })
  const update = (patch: Partial<ListState>) => setState(last => ({ ...last, ...patch }))
  // Once is enough: Back or a reload does not open the window again.
  const [{ add }, setAddress] = useUrlState(parseAddress, writeAddress)
  useEffect(() => { if (add) setAddress({ add: false }) }, [add, setAddress])
  const all = data?.clients
  const rows = useMemo(() => applyListState(
    (all ?? []).map(client => ({ ...client, sessions: clientFigures(usage.data, client.client_id)?.sessions })), state,
  ), [all, usage.data, state])

  const [open, setOpen] = useState<string | null>(null)
  const shown = all?.find(client => client.client_id === open)
  const sidePane = useRef<HTMLDivElement>(null)
  const setNotificationsOpen = useNotificationsStore(store => store.setOpen)
  const quickview = (id: string | null) => {
    // Notifications would lie under or over this pane.
    if (id) setNotificationsOpen(false)
    setOpen(id)
  }
  // The page holds this question: the note and the switch, which both open it, can go away.
  const [asking, setAsking] = useState<{ required: boolean; from?: HTMLElement } | null>(null)

  const bar = useRef<HTMLDivElement>(null)
  const search = () => bar.current?.querySelector('input')
  const filtered = Boolean(state.q.trim() || state.status)
  const clear = (event: MouseEvent) => {
    update({ q: '', status: '' })
    // The button goes away, so the keyboard goes on from the search box. Not after
    // a tap (`detail` is 0 for a key), which would open a phone's keyboard.
    if (event.detail === 0) search()?.focus()
  }
  const sortBy = (field: SortField) => update({ sort: field, dir: naturalDir(field) })
  const sort = {
    sort: state,
    onSort: (field: SortField) => field === state.sort ? update({ dir: state.dir === 'asc' ? 'desc' : 'asc' }) : sortBy(field),
  }

  return (
    <div className="flex flex-col gap-6 px-8 pt-[30px] pb-12 max-md:px-3.5 max-md:pt-5">
      <PageHeader title="Clients" description="Each client has its own token to send work to your agents." action={<CreateClient asked={add} />} />
      {requirement && !requirement.required ? (
        <div className="flex max-w-[880px] items-center gap-3 rounded-[10px] bg-status-warning-soft py-2.5 pr-2.5 pl-4 text-[13.5px] text-status-warning max-md:flex-wrap">
          <ShieldAlert aria-hidden="true" className="size-[17px] shrink-0" />
          <p className="min-w-0 flex-1">Any client that can reach this Hybro can use your agents without a token.</p>
          <Button variant="secondary" size="console" onClick={event => setAsking({ required: true, from: event.currentTarget })}>Require tokens</Button>
        </div>
      ) : null}
      <div className="flex flex-col gap-3">
        <div ref={bar} className="flex flex-wrap items-center gap-2">
          <SearchBox label="Search clients" value={state.q} onChange={q => update({ q })} />
          <FilterBox label="Status" value={state.status ? [state.status] : []} options={STATUSES} onChange={([status = '']: (ClientStatus | '')[]) => update({ status })} anyLabel="All" />
          <FilterBox label="Sort" value={[state.sort]} options={SORTS} onChange={([field]) => sortBy(field)} />
          {filtered ? <Button variant="link" className="h-auto px-0 font-normal max-md:min-h-11" onClick={clear}>Clear</Button> : null}
          <span role="status" className="sr-only">{all ? `${rows.length} ${rows.length === 1 ? 'client' : 'clients'}${filtered ? ' shown' : ''}` : null}</span>
        </div>

        <div className="@container -mx-3 max-md:-mx-2">
          <table aria-label="Clients" className="w-full table-fixed border-separate border-spacing-0 text-[13.5px]">
            <thead>
              <tr>
                {COLUMNS.map(({ label, field, className }) => field
                  ? <SortHeader key={label} label={label} field={field} className={className} {...sort} />
                  : <ColumnHeader key={label} className={className}>{label}</ColumnHeader>)}
              </tr>
            </thead>
            <tbody>
              {isPending ? Array.from({ length: 5 }, (_, index) => (
                <tr key={index}><td colSpan={6} className="h-12 px-3 max-md:px-2"><Skeleton className="h-5" /></td></tr>
              )) : rows.map(client => (
                <ClientRow
                  key={client.client_id}
                  client={client}
                  now={now}
                  selected={client.client_id === open}
                  onQuickview={() => {
                    quickview(client.client_id)
                    // An open pane takes the focus; after an arrow, the arrow keeps it.
                    sidePane.current?.focus()
                  }}
                />
              ))}
            </tbody>
          </table>
        </div>

        {isError && !all ? <LoadError onRetry={() => { void refetch() }}>Clients couldn&apos;t load.</LoadError> : null}
        {all && usage.isError && !usage.data ? <LoadError onRetry={() => { void usage.refetch() }}>The session counts couldn&apos;t load.</LoadError> : null}
        {all && !rows.length ? (
          <div className="flex flex-col items-start gap-2.5 py-11 text-[13.5px] text-muted-foreground">
            No clients match.
            <Button variant="link" className="h-auto px-0 font-normal max-md:min-h-11" onClick={clear}>Clear search and filters</Button>
          </div>
        ) : null}
        {all?.every(client => client.managed) ? (
          <p className="pt-3 text-[13.5px] text-muted-foreground">Create a client for each app, assistant, or script that sends work to your agents.</p>
        ) : null}
      </div>
      <RequirementSwitch onChange={required => setAsking({ required })} />

      {shown ? <ClientPane ref={sidePane} client={shown} rows={rows} now={now} onOpen={quickview} focusFallback={search} /> : null}
      {asking ? (
        <RequirementWindow
          required={asking.required}
          onClose={() => setAsking(null)}
          returnFocus={() => (asking.from?.isConnected ? asking.from : document.getElementById(REQUIREMENT_SWITCH_ID))?.focus()}
        />
      ) : null}
    </div>
  )
}
