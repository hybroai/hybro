'use client'

import { useRef, useState, type ReactNode } from 'react'
import { Loader2 } from 'lucide-react'
import { ColumnHeader, DataRow, SortHeader } from '@/components/data-table'
import { SidePane } from '@/components/side-pane'
import { StatusIndicator } from '@/components/status-indicator'
import { Button } from '@/components/ui/button'
import { Skeleton } from '@/components/ui/skeleton'
import type { SessionList } from '@/hooks/useSessions'
import type { SessionSummary } from '@/lib/api/session'
import { routes } from '@/lib/routes'
import { NO_TOKEN_CLIENT_ID } from '@/lib/session-conversation'
import { formatAgo, sessionClientLabel, sessionClientName } from '@/lib/session-format'
import {
  applySessionListState, DEFAULT_SESSION_LIST_STATE, sessionName, sessionStatusOf, type SessionSortDir, type SessionSortField,
} from '@/lib/session-list-state'
import { SESSION_STATUS } from '@/lib/status'
import { cn } from '@/lib/utils'
import { useNotificationsStore } from '@/stores/notifications-store'
import { MessageDots, messageCount } from './message-dots'
import { SessionPane } from './session-pane'

const PAGE = 100

// Columns go by the table's width, not the window's: the menu takes part of the
// window. The name takes what the fixed columns leave, at least 150px, and gets
// the value of each column that has no room as a line below it.
const CLIENT = { cell: 'hidden w-[18%] @min-[864px]:table-cell', note: '@min-[864px]:hidden' }
const TIME = { cell: 'hidden w-[138px] @min-[704px]:table-cell', note: '@min-[704px]:hidden' }
// As the last column it is wider, so that Quickview does not cover the dots.
const DOTS = { cell: 'hidden w-[262px] @min-[632px]:table-cell @min-[704px]:w-[196px]', note: '@min-[632px]:hidden' }
const COLUMNS: { label: string; field: SessionSortField; className?: string }[] = [
  { label: 'Session', field: 'name' },
  { label: 'Client', field: 'client', className: CLIENT.cell },
  { label: 'Status', field: 'status', className: 'w-[146px] @min-[632px]:w-[196px]' },
  { label: 'Messages sent', field: 'messages', className: DOTS.cell },
  { label: 'Last activity', field: 'updated', className: TIME.cell },
]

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

/** How many the next "Show more" loads. */
export function moreSessions(list: SessionList): number {
  return list.hasNextPage ? Math.min(PAGE, list.total - list.sessions.length) : 0
}

/** Sessions with their side pane, "Show more", and what stands there while they load, fail or are none. */
export function SessionsTable({ list, rows: given, sort, partial = false, empty, focusFallback }: {
  list: SessionList
  /** What of `list` it shows, in this order. Without it all of them, the last active first. */
  rows?: SessionSummary[]
  /** Its titles then sort. */
  sort?: { sort: { sort: SessionSortField; dir: SessionSortDir }; onSort: (field: SessionSortField) => void }
  /** `rows` leaves out what is not loaded yet. */
  partial?: boolean
  /** Shows when there are no rows. */
  empty: ReactNode
  /** Gets the focus when the pane closes and its row is gone. */
  focusFallback: () => HTMLElement | null | undefined
}) {
  const rows = given ?? applySessionListState(list.sessions, DEFAULT_SESSION_LIST_STATE)
  const more = moreSessions(list)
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

  return (
    <div className="flex flex-col gap-3">
      <div className="@container -mx-3 max-md:-mx-2">
        <table aria-label="Sessions" className="w-full table-fixed border-separate border-spacing-0 text-[13.5px]">
          <thead>
            <tr>
              {COLUMNS.map(({ label, field, className }) => sort
                ? <SortHeader key={field} label={label} field={field} className={className} {...sort} />
                : <ColumnHeader key={field} className={className}>{label}</ColumnHeader>)}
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
        <div className="flex flex-col items-start gap-2.5 py-11 text-[13.5px] text-muted-foreground">{empty}</div>
      ) : null}
      {list.isFetchNextPageError ? <p role="alert" className="text-[13px] text-status-error">Older sessions couldn&apos;t load. Try again.</p> : null}
      {partial && rows.length ? (
        <p className="text-[13px] text-muted-foreground">{`Search, status, created date and order cover only the ${list.sessions.length} sessions loaded so far.`}</p>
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
          returnFocus={() => (document.getElementById(rowId(pane.id)) ?? focusFallback())?.focus()}
        >
          <SessionPane sessionId={pane.id} />
        </SidePane>
      ) : null}
    </div>
  )
}
