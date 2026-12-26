'use client'

import { useCallback, useEffect, useLayoutEffect, useMemo, useRef, useState, useSyncExternalStore, type FocusEvent, type MouseEvent, type ReactNode } from 'react'
import Link from 'next/link'
import { useRouter } from 'next/navigation'
import { useMutation, useQueryClient } from '@tanstack/react-query'
import { Bot, Clock, Link2, Loader2, MessageCircle, Plug, Trash2 } from 'lucide-react'
import { toast } from 'sonner'
import { ConfirmDialog } from '@/components/confirm-dialog'
import { CopyButton } from '@/components/copy-button'
import { DetailList } from '@/components/detail-list'
import { SearchBox } from '@/components/filter-box'
import { StatusIndicator } from '@/components/status-indicator'
import {
  Breadcrumb, BreadcrumbItem, BreadcrumbLink, BreadcrumbList, BreadcrumbPage, BreadcrumbSeparator,
} from '@/components/ui/breadcrumb'
import { Button } from '@/components/ui/button'
import { Skeleton } from '@/components/ui/skeleton'
import { Tabs, TabsContent, TabsList, TabsTrigger } from '@/components/ui/tabs'
import { closeSession, deleteSession, type SessionRecord } from '@/lib/api/session'
import { recordKey, stepsKey, useSessionConversation } from '@/hooks/useSessionConversation'
import { usePageOrigin } from '@/hooks/usePageOrigin'
import { ApiError } from '@/lib/api-client'
import { useAuth } from '@/lib/auth'
import { getFileIcon } from '@/lib/file-icon-utils'
import { routes } from '@/lib/routes'
import { boxHolds, messageEntries, NO_TOKEN_CLIENT_ID, sessionFiles, type FileEntry } from '@/lib/session-conversation'
import {
  formatAgo, formatFileSize, formatMessageTime, formatSessionDuration, formatSessionTime, sessionClientLabel, sessionClientName,
} from '@/lib/session-format'
import { SESSION_LIST_QUERY_STORAGE_KEY, sessionName } from '@/lib/session-list-state'
import { SESSION_STATUS, sessionStatus } from '@/lib/status'
import { ClientLabel } from './client-label'
import { Conversation, type ShownMessage } from './conversation'
import { FileWindow } from './file-window'
import { laneAgents, Lanes } from './lanes'

// The remembered list view only changes on the list page, so there is
// nothing to subscribe to here.
const noSubscription = () => () => {}

function listHref(): string {
  try {
    const query = window.sessionStorage.getItem(SESSION_LIST_QUERY_STORAGE_KEY)
    return query ? `${routes.sessions}?${query}` : routes.sessions
  } catch {
    return routes.sessions
  }
}

/** Scrolls so that `element` is not hidden under the sticky strip. */
function keepClear(element: HTMLElement, strip: HTMLElement | null) {
  const hidden = strip ? strip.getBoundingClientRect().bottom - element.getBoundingClientRect().top : 0
  if (hidden > 0) window.scrollBy(0, -hidden)
}

const count = (value: number, word: string) => `${value} ${word}${value === 1 ? '' : 's'}`

function PageShell({ backHref, title, children }: { backHref: string; title?: string; children: ReactNode }) {
  return (
    <div className="flex flex-col gap-6 px-8 pt-[30px] pb-12 max-md:px-3.5 max-md:pt-5">
      <Breadcrumb className="-mb-3.5">
        <BreadcrumbList className="flex-nowrap gap-2 text-[13px] sm:gap-2">
          <BreadcrumbItem><BreadcrumbLink asChild><Link href={backHref}>Sessions</Link></BreadcrumbLink></BreadcrumbItem>
          {title ? (
            <>
              <BreadcrumbSeparator />
              <BreadcrumbItem className="min-w-0"><BreadcrumbPage className="truncate text-muted-foreground">{title}</BreadcrumbPage></BreadcrumbItem>
            </>
          ) : null}
        </BreadcrumbList>
      </Breadcrumb>
      {children}
    </div>
  )
}

function FileRow({ entry, today }: { entry: FileEntry; today: string }) {
  const { file, by, at } = entry
  const { icon: Icon } = getFileIcon(file.mime_type, file.name)
  return (
    <FileWindow entry={entry}>
      <button type="button" className="group flex min-h-[46px] w-full cursor-pointer items-center gap-[11px] py-[7px] text-left text-[13.5px]">
        <Icon className="size-4 shrink-0 text-muted-foreground" aria-hidden="true" />
        <span className="min-w-0 flex-1 wrap-anywhere">
          <span className="block underline-offset-[3px] group-hover:underline">{file.name}</span>
          <span className="block text-[12.5px] text-muted-foreground">{[by, formatMessageTime(at, today)].filter(Boolean).join(', ')}</span>
        </span>
        <span className="shrink-0 text-[13px] text-muted-foreground">{formatFileSize(file.size_bytes)}</span>
      </button>
    </FileWindow>
  )
}

export function SessionPage({ sessionId, message = null }: { sessionId: string; message?: string | null }) {
  const { getToken } = useAuth()
  const queryClient = useQueryClient()
  const router = useRouter()
  const origin = usePageOrigin()
  const backHref = useSyncExternalStore(noSubscription, listHref, () => routes.sessions)
  // From the start of a delete until it fails, the reads stop and Close and
  // Delete stay disabled: a deleted session reads as not found, which would
  // show the error state before the page leaves, and a 404 that leaves must
  // not offer the buttons again while the page navigates.
  const [removing, setRemoving] = useState(false)
  const [words, setWords] = useState('')
  const [agent, setAgent] = useState<string | null>(null)
  const [tab, setTab] = useState('session')
  const query = words.trim()
  const filtered = query !== '' || agent !== null
  const needsAll = query !== '' || tab === 'files'
  const {
    record, steps, sessionSteps, state, canLoadEarlier, loadingEarlier, loadEarlier, allLoaded, allFailed, retryAll, refresh,
  } = useSessionConversation(sessionId, { removing, all: needsAll, message })

  const strip = useRef<HTMLDivElement>(null)

  // Keep the reader's place when earlier messages are added above: find the one
  // that was first, and scroll by how far it moved. Messages are found through a
  // map, never a selector built from a client's free-text id. While something is
  // filtered there is no place to keep: the results stay at the top.
  const elements = useRef(new Map<string, HTMLElement>())
  const firstStep = useRef<{ id: string; top: number } | null>(null)
  const firstStepId = filtered ? null : sessionSteps[0]?.step_id ?? null
  useLayoutEffect(() => {
    const previous = firstStep.current
    if (previous && firstStepId !== null && previous.id !== firstStepId) {
      const element = elements.current.get(previous.id)
      if (element) {
        const moved = element.getBoundingClientRect().top + window.scrollY - previous.top
        if (moved) window.scrollBy(0, moved)
      }
    }
    const first = firstStepId !== null ? elements.current.get(firstStepId) : undefined
    firstStep.current = first && firstStepId !== null
      ? { id: firstStepId, top: first.getBoundingClientRect().top + window.scrollY }
      : null
  })

  // The message to go to; each jump is a new object, so the same one works twice.
  const [target, setTarget] = useState(message === null ? null : { id: message })
  const reached = useRef<typeof target>(null)
  const targetLoaded = target !== null && sessionSteps.some(step => step.step_id === target.id)
  useEffect(() => {
    if (!targetLoaded || reached.current === target) return
    reached.current = target
    const element = elements.current.get(target!.id)
    // Someone who is finding something by then keeps the place and the focus.
    if (!element || filtered) return
    element.scrollIntoView({ block: 'start' })
    keepClear(element, strip.current)
    element.focus({ preventScroll: true })
  }, [target, targetLoaded, filtered])

  const showAll = useCallback(() => {
    setWords('')
    setAgent(null)
  }, [])
  const clearFind = (event: MouseEvent) => {
    showAll()
    // The button goes away, so the keyboard focus goes to the box beside it. Not
    // after a tap (`detail` is 0 for a key), which would open a phone's keyboard.
    if (event.detail === 0) strip.current?.querySelector('input')?.focus()
  }
  // The browser does not scroll to what is inside the window but under the strip.
  const onFocus = ({ target, currentTarget, relatedTarget }: FocusEvent<HTMLElement>) => {
    // A file window is a child in React only.
    // Without `relatedTarget` the focus did not move: the browser's window became active again.
    if (relatedTarget && currentTarget.contains(target) && target.matches(':focus-visible')) keepClear(target, strip.current)
  }
  const goTo = (id: string) => {
    showAll()
    setTarget({ id })
  }

  const close = useMutation({
    mutationFn: () => closeSession(sessionId, getToken),
    onSuccess: closed => {
      queryClient.setQueryData<SessionRecord>(recordKey(sessionId), current => current && {
        ...current,
        status: closed.status,
        state: closed.status === 'closed' ? 'closed' : current.state,
        closed_at: current.closed_at ?? new Date().toISOString(),
      })
      void refresh()
    },
    onError: () => toast.error("The session couldn't be closed. Try again."),
  })

  // The session is gone, also when another delete was first (404), so both go
  // back to the list.
  const leave = (text: string) => {
    toast.success(text)
    void queryClient.invalidateQueries({ queryKey: ['sessions'] })
    router.replace(backHref)
  }
  const remove = useMutation({
    mutationFn: () => deleteSession(sessionId, getToken),
    onMutate: async () => {
      setRemoving(true)
      await Promise.all([
        queryClient.cancelQueries({ queryKey: recordKey(sessionId) }),
        queryClient.cancelQueries({ queryKey: stepsKey(sessionId) }),
      ])
    },
    onSuccess: () => leave('Session deleted.'),
    onError: error => {
      if (error instanceof ApiError && error.status === 404) {
        leave('The session was already deleted.')
      } else {
        setRemoving(false)
        toast.error("The session couldn't be deleted. Try again.")
      }
    },
  })

  const client = record.data?.client
  const total = steps.data?.total_steps ?? 0
  const shown = useMemo((): ShownMessage[] => {
    if (!client) return []
    return sessionSteps.flatMap((step, index): ShownMessage[] => {
      if (agent !== null && step.agent_id !== agent) return []
      const number = total - sessionSteps.length + index + 1
      if (!query) return [{ step, number, only: null }]
      const found = messageEntries(step, client).flatMap((entry, at) => entry.kind === 'box' && boxHolds(entry, query) ? [at] : [])
      return found.length ? [{ step, number, only: found.join() }] : []
    })
  }, [sessionSteps, client, total, agent, query])
  const files = useMemo(() => client ? sessionFiles(sessionSteps, client) : [], [sessionSteps, client])

  if (record.isLoading) {
    return (
      <PageShell backHref={backHref}>
        <div className="flex flex-col gap-4" role="status" aria-label="Loading session">
          <Skeleton className="h-8 w-80 max-w-full" />
          <Skeleton className="h-24 w-full max-w-3xl" />
        </div>
      </PageShell>
    )
  }
  // A later read that fails keeps what the page shows, unless the session is gone.
  if (!record.data || (record.error instanceof ApiError && record.error.status === 404)) {
    return (
      <PageShell backHref={backHref}>
        <p className="text-sm text-muted-foreground">This session was not found.</p>
      </PageShell>
    )
  }

  const data = record.data
  const title = sessionName(data)
  // The time of the last read. Every poll moves it and draws the page again, also
  // when nothing else changed, so "1 min ago" and the lanes need no timer.
  const now = Math.max(record.dataUpdatedAt, steps.dataUpdatedAt)
  const today = new Date(now).toDateString()
  const ago = formatAgo(data.last_activity_at, now)
  const held = sessionSteps.find(step => step.state === 'waiting_on_owner')
  const lanes = sessionSteps.length > 1 ? laneAgents(sessionSteps).size : 0
  const label = data.client.client_id === NO_TOKEN_CLIENT_ID ? sessionClientLabel(data) : null
  const workingTime = sessionSteps.reduce((sum, step) => sum + (step.duration_ms ?? 0), 0)
  const busy = close.isPending || removing

  // Shown where the older messages will be.
  const older = needsAll && !allLoaded ? (
    allFailed ? (
      <p className="flex flex-wrap items-center gap-2 text-[13px] text-status-error" role="alert">
        Some older messages couldn&apos;t load.
        <Button variant="secondary" size="sm" className="max-md:h-11" onClick={retryAll}>Retry</Button>
      </p>
    ) : (
      <p role="status" className="flex items-center gap-2 text-[13px] text-muted-foreground">
        <Loader2 className="size-[15px] animate-spin motion-reduce:animate-none" aria-hidden="true" />Loading the older messages
      </p>
    )
  ) : null

  return (
    <PageShell backHref={backHref} title={title}>
      <header className="relative flex flex-wrap items-start justify-between gap-4">
        <div className="min-w-0 flex-[1_1_320px]">
          <div className="flex min-w-0 flex-wrap items-center gap-x-3.5 gap-y-2">
            <h1 className="min-w-0 font-title text-[29px] leading-[1.25] wrap-anywhere">{title}</h1>
            <StatusIndicator view={SESSION_STATUS[sessionStatus({ state: state ?? data.state, reason: data.reason, clientId: data.client.client_id })]} className="text-[13px]" />
          </div>
          <ul className="flex flex-wrap gap-x-[18px] gap-y-1 text-[13px] text-muted-foreground [&_li]:inline-flex [&_li]:min-w-0 [&_li]:items-center [&_li]:gap-1.5 [&_svg]:size-[15px] [&_svg]:shrink-0">
            <li><Plug aria-hidden="true" /><span className="min-w-0 wrap-anywhere">{sessionClientName(data)}</span></li>
            <li><Bot aria-hidden="true" />{count(data.agents.length, 'agent')}</li>
            {steps.data ? <li><MessageCircle aria-hidden="true" />{`${count(total, 'message')} sent`}</li> : null}
            <li><Clock aria-hidden="true" /><time dateTime={data.last_activity_at} title={formatSessionTime(data.last_activity_at)}>{ago}</time></li>
          </ul>
        </div>
        <div className="flex flex-wrap items-center gap-2">
          {data.status === 'open' ? (
            <ConfirmDialog
              trigger={<Button variant="secondary" size="console">Close session</Button>}
              title="Close this session?"
              text="Clients can no longer send messages to it, and agents that are still working are stopped."
              action="Close session"
              disabled={busy}
              onConfirm={() => close.mutate()}
            />
          ) : null}
          <CopyButton value={`${origin}${routes.session(sessionId)}`} label="Copy link"><Link2 aria-hidden="true" />Copy link</CopyButton>
          {held ? <Button size="console" onClick={() => goTo(held.step_id)}>Review request</Button> : null}
        </div>
        {/* Out of flow in the gap under the head, so it never moves the messages. */}
        {steps.isError && steps.data ? (
          <p role="status" className="absolute top-full right-0 mt-0.5 text-xs text-muted-foreground">Couldn&apos;t refresh. Retrying.</p>
        ) : null}
      </header>

      {/* The page keeps the reader's place itself when earlier messages load. */}
      <div className="grid items-start gap-7 [overflow-anchor:none] min-[1000px]:grid-cols-[minmax(0,1fr)_minmax(300px,32%)]">
        <section
          aria-label="Conversation"
          className="min-w-0"
        >
          <div ref={strip} className="top-(--topbar-height) z-10 flex flex-col gap-3 bg-background pt-0.5 pb-5 md:sticky">
            <div className="flex items-center justify-between gap-2">
              <SearchBox label="Find in session" value={words} onChange={setWords} />
              {filtered ? <Button variant="link" className="h-auto px-0 max-md:min-h-11" onClick={clearFind}>Show all</Button> : null}
            </div>
            {lanes ? <Lanes steps={sessionSteps} client={data.client} now={now} selected={agent} onSelect={setAgent} onJump={goTo} /> : null}
          </div>
          <div className="flex flex-col gap-[18px]" onFocus={onFocus}>
            {older ?? (canLoadEarlier && steps.data ? (
              <Button variant="secondary" size="sm" className="w-fit max-md:h-11" disabled={loadingEarlier} onClick={() => { void loadEarlier() }}>
                {loadingEarlier ? <Loader2 className="animate-spin" data-icon="inline-start" aria-hidden="true" /> : null}
                Show earlier messages
              </Button>
            ) : null)}
            {steps.isLoading ? <Skeleton className="h-24 w-full" /> : null}
            {steps.isError && !steps.data ? <p className="text-sm text-status-error">The record couldn&apos;t load. It refreshes automatically.</p> : null}
            {steps.data && total === 0 ? <p className="text-sm text-muted-foreground">No messages yet.</p> : null}
            {total > 0 && shown.length === 0 && (allLoaded || !query) ? <p role="status" className="text-sm text-muted-foreground">No messages match.</p> : null}
            <Conversation
              messages={shown}
              sessionId={sessionId}
              client={data.client}
              today={today}
              refresh={refresh}
              elements={elements}
              marked={target?.id}
              closedAt={filtered ? null : data.closed_at}
            />
          </div>
        </section>

        <aside
          aria-label="Details"
          className="min-w-0 rounded-xl bg-card px-[18px] pt-4 pb-[18px] min-[1000px]:sticky min-[1000px]:top-[calc(var(--topbar-height)+1.5rem)] min-[1000px]:max-h-[calc(100dvh-var(--topbar-height)-3rem)] min-[1000px]:overflow-y-auto"
        >
          <Tabs value={tab} onValueChange={setTab} className="gap-4">
            <TabsList
              variant="line"
              aria-label="Details"
              className="-mt-1.5 w-full justify-start gap-[22px] border-b p-0 group-data-[orientation=horizontal]/tabs:h-auto"
            >
              {[['session', 'Session'], ['files', allLoaded ? `Files (${files.length})` : 'Files']].map(([value, name]) => (
                <TabsTrigger
                  key={value}
                  value={value}
                  className="h-auto flex-none rounded-none px-0 pt-2 pb-2.5 text-[13.5px] font-normal group-data-[orientation=horizontal]/tabs:after:-bottom-px max-md:min-h-11"
                >
                  {name}
                </TabsTrigger>
              ))}
            </TabsList>
            <TabsContent value="session" className="flex flex-col gap-4">
              <DetailList rows={[
                ['Client', sessionClientName(data)],
                ...(label ? [['Name it gave itself', <ClientLabel key="label" label={label} className="block text-[13px]" />] as [string, ReactNode]] : []),
                ['Agents', data.agents.length ? (
                  <span key="agents" className="flex flex-wrap gap-x-3 gap-y-0.5">
                    {data.agents.map(({ agent_id: id, name }) => (
                      <Link key={id} href={routes.networkAgent(id)} className="text-link underline-offset-[3px] hover:underline">{name || id}</Link>
                    ))}
                  </span>
                ) : 'None yet'],
                ['Created', <time key="created" dateTime={data.opened_at}>{formatSessionTime(data.opened_at)}</time>],
                ['Last activity', <time key="activity" dateTime={data.last_activity_at}>{ago}</time>],
                ...(allLoaded ? [['Working time', workingTime ? formatSessionDuration(workingTime) : 'None yet'] as [string, ReactNode]] : []),
                ['Session ID', (
                  <span key="id" className="flex min-w-0 items-center gap-1">
                    <span className="min-w-0 truncate font-mono text-xs leading-[inherit]" title={data.session_id}>{data.session_id}</span>
                    <CopyButton value={data.session_id} label="Copy session ID" />
                  </span>
                )],
              ]} />
              <ConfirmDialog
                trigger={<Button variant="destructive" size="console" className="w-fit"><Trash2 aria-hidden="true" />Delete</Button>}
                title="Delete this session?"
                text="Its messages and files are removed for good. This cannot be undone."
                action="Delete"
                destructive
                disabled={busy}
                onConfirm={() => remove.mutate()}
              />
            </TabsContent>
            <TabsContent value="files" className="flex flex-col gap-3">
              {older}
              {files.length ? (
                <ul className="divide-y">{files.map(entry => <li key={entry.file.file_id}><FileRow entry={entry} today={today} /></li>)}</ul>
              ) : allLoaded ? <p className="text-[13px] text-muted-foreground">No files in this session.</p> : null}
            </TabsContent>
          </Tabs>
        </aside>
      </div>
    </PageShell>
  )
}
