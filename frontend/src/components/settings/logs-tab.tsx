'use client'

import { useRef, useState, type ReactNode } from 'react'
import Link from 'next/link'
import { useSearchParams } from 'next/navigation'
import { useInfiniteQuery } from '@tanstack/react-query'
import { CircleX, Copy, Info, Loader2, TriangleAlert, type LucideIcon } from 'lucide-react'
import { CopyButton } from '@/components/copy-button'
import { ColumnHeader } from '@/components/data-table'
import { DetailList } from '@/components/detail-list'
import { FilterBox } from '@/components/filter-box'
import { WINDOW_CLASS } from '@/components/settings/form-rows'
import { Button } from '@/components/ui/button'
import { Dialog, DialogContent, DialogHeader, DialogTitle } from '@/components/ui/dialog'
import { Skeleton } from '@/components/ui/skeleton'
import { useNetworks } from '@/hooks/useNetworks'
import { useSessions } from '@/hooks/useSessions'
import { readLog, type LogEntry } from '@/lib/api/diagnostics'
import { useUser } from '@/lib/auth'
import { logEventText } from '@/lib/log-events'
import { routes } from '@/lib/routes'
import { formatMessageTime, formatSessionTime } from '@/lib/session-format'
import { sessionName } from '@/lib/session-list-state'
import { cn } from '@/lib/utils'

const LEVELS = [{ value: 'warning', label: 'Warnings and errors' }, { value: 'error', label: 'Errors only' }]
const TIMES = [{ value: '1h', label: 'Last hour', hours: 1 }, { value: '24h', label: 'Last 24 hours', hours: 24 }]

const LEVEL_LOOK: Record<string, { label: string; icon: LucideIcon; text: string }> = {
  info: { label: 'Info', icon: Info, text: 'text-muted-foreground' },
  warning: { label: 'Warning', icon: TriangleAlert, text: 'text-status-warning' },
  error: { label: 'Error', icon: CircleX, text: 'text-status-error' },
  critical: { label: 'Critical', icon: CircleX, text: 'text-status-error' },
}
const levelLook = (level: string) => LEVEL_LOOK[level] ?? { ...LEVEL_LOOK.info, label: level }

/** What an entry is about: a session, else an agent. */
interface About { kind: 'Session' | 'Agent'; name: string; href: string }

const asText = (value: unknown) => (value === null ? 'none' : typeof value === 'object' ? JSON.stringify(value) : String(value))

const setFilter = (patch: { level?: string; time?: string }) => {
  const query = new URLSearchParams(window.location.search)
  for (const [name, value] of Object.entries(patch)) {
    if (value) query.set(name, value)
    else query.delete(name)
  }
  // Next follows it, and asks no server. It replaces the entry, so Back leaves the log.
  window.history.replaceState(null, '', `?${query}`)
}

/** One entry with all it holds. */
function LogWindow({ entry, about, onClose, returnFocus }: { entry: LogEntry; about: About | null; onClose: () => void; returnFocus: () => void }) {
  const rows: [label: string, value: string, code?: true][] = [
    ['Time', formatSessionTime(entry.timestamp)],
    ['Level', levelLook(entry.level).label],
    ...(about ? [[about.kind, about.name] as [string, string]] : []),
    ['Event', entry.event, true],
    ...Object.entries(entry.fields).map(([name, value]): [string, string, true] => [name, asText(value), true]),
    ...(entry.trace_id ? [['Trace ID', entry.trace_id, true] as [string, string, true]] : []),
  ]
  return (
    <Dialog open onOpenChange={open => { if (!open) onClose() }}>
      <DialogContent
        aria-describedby={undefined}
        className={WINDOW_CLASS}
        // Safari gives a clicked button no focus, so the window does not know where it came from.
        onCloseAutoFocus={event => {
          event.preventDefault()
          returnFocus()
        }}
      >
        <DialogHeader><DialogTitle>{logEventText(entry)}</DialogTitle></DialogHeader>
        <DetailList
          className="grid-cols-[128px_minmax(0,1fr)] max-sm:grid-cols-[112px_minmax(0,1fr)] [&>dt]:wrap-anywhere"
          rows={rows.map(([label, value, code]): [string, ReactNode] => [label, code ? <span className="font-mono text-[12.5px]">{value}</span> : value])}
        />
        <div className="flex flex-wrap justify-end gap-2">
          <CopyButton value={rows.map(([label, value]) => `${label}: ${value}`).join('\n')} label="Copy">
            <Copy aria-hidden="true" />Copy
          </CopyButton>
          {about ? <Button asChild size="console"><Link href={about.href}>Open {about.kind.toLowerCase()}</Link></Button> : null}
        </div>
      </DialogContent>
    </Dialog>
  )
}

/** What Hybro wrote down, newest first. */
export function LogsTab() {
  const params = useSearchParams()
  const level = LEVELS.find(({ value }) => value === params.get('level'))?.value
  const time = TIMES.find(({ value }) => value === params.get('time'))
  const log = useInfiniteQuery({
    queryKey: ['diagnostics', 'log', level, time?.value],
    queryFn: async ({ signal, pageParam }) => {
      // Counted when the first page is read; the older pages start from the same time.
      const since = pageParam ? pageParam.since : time ? new Date(Date.now() - time.hours * 3_600_000).toISOString() : undefined
      const { entries, before } = await readLog({ level, since, before: pageParam?.before }, signal)
      return { entries, next: before ? { since, before } : undefined }
    },
    initialPageParam: undefined as { since: string | undefined; before: string } | undefined,
    getNextPageParam: page => page.next,
    // "Retry" is on the page.
    retry: false,
    staleTime: 0,
    refetchOnWindowFocus: true,
  })
  const entries = log.data?.pages.flatMap(page => page.entries) ?? []
  const today = new Date(log.dataUpdatedAt).toDateString()

  const { user } = useUser()
  const { directory } = useNetworks()
  // The notifications hold this list too, so it is one request. A session that is not in it shows its id.
  const sessions = useSessions({ userId: user?.id ?? '', enabled: Boolean(user) }).data?.sessions
  const aboutOf = ({ fields: { session_id: sessionId, agent_id: agentId } }: LogEntry): About | null => {
    if (typeof sessionId === 'string') {
      const session = sessions?.find(item => item.session_id === sessionId)
      return { kind: 'Session', name: session ? sessionName(session) : sessionId.slice(0, 8), href: routes.session(sessionId) }
    }
    if (typeof agentId === 'string') {
      return { kind: 'Agent', name: directory.find(agent => agent.id === agentId)?.name ?? agentId.slice(0, 8), href: routes.networkAgent(agentId) }
    }
    return null
  }

  const [shown, setShown] = useState<LogEntry | null>(null)
  const opener = useRef<HTMLElement>(null)
  const footer = useRef<HTMLParagraphElement>(null)
  const [added, setAdded] = useState<number | null>(null)
  const loadOlder = async (button: HTMLElement) => {
    setAdded(null)
    const query = window.location.search
    const { data, isFetchNextPageError, hasNextPage } = await log.fetchNextPage()
    // Other filters by now: this answer is about their entries.
    if (isFetchNextPageError || window.location.search !== query) return
    setAdded(data?.pages.at(-1)?.entries.length ?? 0)
    // The button goes away with the last page.
    if (!hasNextPage && [button, document.body].includes(document.activeElement as HTMLElement)) footer.current?.focus({ preventScroll: true })
  }

  const filters = useRef<HTMLDivElement>(null)
  /** "Clear" and "Retry" go away when they are used. */
  const focusFilters = () => filters.current?.querySelector('select')?.focus()
  const clear = (
    <Button
      variant="link"
      className="h-auto px-0 font-normal max-md:min-h-11"
      onClick={() => {
        setFilter({ level: undefined, time: undefined })
        focusFilters()
      }}
    >
      Clear
    </Button>
  )
  const filtered = level !== undefined || time !== undefined

  return (
    <div className="flex flex-col gap-3">
      <div ref={filters} className="flex flex-wrap items-center gap-2">
        <FilterBox label="Level" value={level ? [level] : []} options={LEVELS} onChange={([next]) => setFilter({ level: next })} anyLabel="All" />
        <FilterBox label="Time" value={time ? [time.value] : []} options={TIMES} onChange={([next]) => setFilter({ time: next })} anyLabel="Any time" />
        {filtered ? clear : null}
        <span role="status" className="sr-only">{added === null ? null : `${added} older ${added === 1 ? 'entry' : 'entries'} loaded`}</span>
      </div>

      {log.isError && !log.isFetchNextPageError ? (
        <p role="alert" className="flex flex-wrap items-center gap-3 py-2 text-[13.5px]">
          The log couldn&apos;t load.
          <Button variant="secondary" size="console" onClick={() => { focusFilters(); void log.refetch() }}>Retry</Button>
        </p>
      ) : null}
      <div className="@container -mx-3 max-md:-mx-2">
        <table aria-label="Log" className="w-full table-fixed border-separate border-spacing-0 text-[13.5px]">
          <thead>
            <tr>
              <ColumnHeader className="w-[23%] @min-[640px]:w-[18%]">Time</ColumnHeader>
              <ColumnHeader className="w-[29%] @min-[640px]:w-[14%]">Level</ColumnHeader>
              <ColumnHeader>What happened</ColumnHeader>
              <ColumnHeader className="hidden w-[28%] @min-[640px]:table-cell">Session or agent</ColumnHeader>
            </tr>
          </thead>
          <tbody>
            {log.isPending ? Array.from({ length: 5 }, (_, index) => (
              <tr key={index}><td colSpan={4} className="h-12 px-3 max-md:px-2"><Skeleton className="h-5" /></td></tr>
            )) : entries.map(entry => {
              const { label, icon: Icon, text } = levelLook(entry.level)
              const about = aboutOf(entry)?.name
              return (
                // The transform and the fixed height are for Safari, as in `DataRow`.
                <tr key={entry.id} className="relative [transform:translate(0)] text-muted-foreground transition-colors hover:bg-accent has-[:focus-visible]:bg-accent [&:not(:last-child)>td]:border-b [&>td]:h-12 [&>td]:px-3 max-md:[&>td]:px-2">
                  <td className="tabular-nums max-md:text-[12.5px] max-md:leading-tight">
                    <time dateTime={entry.timestamp}>{formatMessageTime(entry.timestamp, today)}</time>
                  </td>
                  <td>
                    <span className={cn('flex items-center gap-[7px] text-[13px]', text)}>
                      <Icon aria-hidden="true" className="size-[15px] shrink-0" />{label}
                    </span>
                  </td>
                  <td className="max-w-0">
                    {/* The button covers the whole row. */}
                    <button
                      type="button"
                      onClick={event => {
                        opener.current = event.currentTarget
                        setShown(entry)
                      }}
                      className="block w-full cursor-pointer truncate text-left text-foreground outline-none after:absolute after:inset-x-0 after:top-0 after:h-12 after:rounded-md after:-outline-offset-2 after:outline-ring focus-visible:after:outline-2"
                    >
                      {logEventText(entry)}
                    </button>
                    {about ? <span className="block truncate text-xs @min-[640px]:hidden">{about}</span> : null}
                  </td>
                  <td className="hidden max-w-0 truncate @min-[640px]:table-cell">{about}</td>
                </tr>
              )
            })}
          </tbody>
        </table>
      </div>

      {log.data && !entries.length ? (
        <div className="flex flex-col items-start gap-2.5 py-11 text-[13.5px] text-muted-foreground">
          {filtered ? <>No entries match.{clear}</> : 'Nothing yet.'}
        </div>
      ) : null}
      {log.isFetchNextPageError ? <p role="alert" className="text-[13px] text-status-error">Older entries couldn&apos;t load. Try again.</p> : null}
      {log.hasNextPage ? (
        // `aria-disabled` and not `disabled`, which drops the keyboard focus.
        <Button
          variant="secondary"
          size="console"
          className="w-fit aria-disabled:cursor-not-allowed aria-disabled:opacity-50"
          aria-disabled={log.isFetchingNextPage}
          onClick={event => { if (!log.isFetchingNextPage) void loadOlder(event.currentTarget) }}
        >
          {log.isFetchingNextPage ? <Loader2 className="animate-spin" aria-hidden="true" /> : null}
          Load older entries
        </Button>
      ) : null}
      <p ref={footer} tabIndex={-1} className="text-[13px] text-muted-foreground outline-none">Newest first. When the log is full, Hybro drops the oldest entries.</p>
      {shown ? <LogWindow entry={shown} about={aboutOf(shown)} onClose={() => setShown(null)} returnFocus={() => opener.current?.focus()} /> : null}
    </div>
  )
}
