'use client'

import { useEffect, useEffectEvent, useRef, useState, type MouseEvent, type ReactNode, type RefObject } from 'react'
import Link from 'next/link'
import { useQueries, useQueryClient, type QueryClient, type QueryKey, type UseQueryResult } from '@tanstack/react-query'
import { CircleCheck, MessageCircle } from 'lucide-react'
import { toast } from 'sonner'
import { HitlResponseBar, type HitlBatchAnswer } from '@/components/composer/HitlResponseBar'
import { ContentPart, FileChip, RuleDecision } from '@/components/sessions/conversation'
import { MessageDots } from '@/components/sessions/message-dots'
import { SidePane } from '@/components/side-pane'
import { Avatar, AvatarImage } from '@/components/ui/avatar'
import { Button } from '@/components/ui/button'
import { Skeleton } from '@/components/ui/skeleton'
import { acquireHitlSubmissionFence } from '@/hooks/room/hitl-submission-fence'
import { waitingChats, waitingSessions } from '@/hooks/useNotifications'
import { recordKey, refreshSession } from '@/hooks/useSessionConversation'
import { sessionsQueryKey } from '@/hooks/useSessions'
import { getAgentAvatarUri } from '@/lib/agent-avatar'
import { ApiError } from '@/lib/api-client'
import { cancelHitl, fetchPendingHitlRequests, respondToHitlBatch } from '@/lib/api/hitl'
import type { RoomHistoryItem } from '@/lib/api/room'
import { getSessionRecord, getSessionSteps, type SessionStep, type SessionSummary } from '@/lib/api/session'
import { useAuth } from '@/lib/auth'
import { pendingQuestions, type PendingQuestion } from '@/lib/hitl/pending-questions'
import { ROOM_HISTORY_QUERY_KEY, roomHistoryQueryKey } from '@/lib/room-history-query'
import { routes } from '@/lib/routes'
import { messageEntries } from '@/lib/session-conversation'
import { formatAgo, sessionClientName } from '@/lib/session-format'
import { sessionName } from '@/lib/session-list-state'
import { cn } from '@/lib/utils'
import { useNotificationsStore } from '@/stores/notifications-store'

/** How many cards of each group it opens with, and "Show more" adds. */
const PAGE = 10
const POLL_MS = 10_000
/** New content waits this long at most, and so long of it for the lists. */
const LIMIT_MS = 5_000
const LIST_LIMIT_MS = 3_000

type GetToken = () => Promise<string | null>

/** A message that a rule holds, by the id of the rule's question. */
interface HeldMessage {
  id: string
  step: SessionStep
}

type Result = 'approve' | 'refuse' | 'sent' | 'rejected' | 'gone'
const RESULT: Record<Exclude<Result, 'gone'>, string> = {
  approve: 'You approved this message.',
  refuse: 'You refused this message.',
  sent: 'Answer sent.',
  rejected: 'You rejected this request.',
}
const MESSAGE_GONE = 'This message no longer waits for you.'
const QUESTION_GONE = 'This question no longer waits for you.'

/** One session or chat, and what its first read brought. It never changes by itself; later reads only end it. */
interface Card<Row, Item> {
  row: Row
  /** `failed` until its Retry, and `gone` when that finds nothing. Empty: answered before the list knew it; it does not show. */
  first: Item[] | 'failed' | 'gone'
}
interface Group<Row, Item> {
  /** Its list could not load. */
  failed: boolean
  cards: Card<Row, Item>[]
}
/** What the pane opened with. */
interface Content {
  /** In the keys of its reads, so that they never start with an older answer. */
  build: number
  limit: number
  at: number
  approvals: Group<SessionSummary, HeldMessage>
  questions: Group<RoomHistoryItem, PendingQuestion>
}

/** Where the cards of one group come from. */
interface Source<Row, Item> {
  listKey: QueryKey
  /** What the list, as last read, says that waits. */
  waiting: () => Row[] | undefined
  idOf: (row: Row) => string
  key: (id: string, build: number) => QueryKey
  read: (id: string, signal: AbortSignal) => Promise<Item[]>
}

/** Runs a read, and gives up after `ms` or when `signal` says so. */
function limited<T>(read: (signal: AbortSignal) => Promise<T>, ms: number, signal: AbortSignal): Promise<T> {
  return new Promise((resolve, reject) => {
    const stop = new AbortController()
    const end = () => {
      stop.abort()
      reject(new Error('The read took too long.'))
    }
    if (signal.aborted) return end()
    const timer = setTimeout(end, ms)
    signal.addEventListener('abort', end, { once: true })
    read(stop.signal).then(resolve, reject).finally(() => clearTimeout(timer))
  })
}

/** Nothing waits in a session or a chat that is deleted. */
function noneIfDeleted(error: unknown): [] {
  if (error instanceof ApiError && error.status === 404) return []
  throw error
}

async function readHeldMessages(sessionId: string, getToken: GetToken, signal: AbortSignal): Promise<HeldMessage[]> {
  // From the oldest one that waits: the list's own steps can leave it out.
  const oldest = (await getSessionRecord(sessionId, getToken, signal)).waiting_question?.step_id
  if (!oldest) return []
  const { steps } = await getSessionSteps(sessionId, getToken, signal, { since: oldest })
  return steps.flatMap(step => {
    const question = step.questions.find(({ asked_by: by, outcome }) => by === 'system' && outcome === 'pending')
    return step.state === 'waiting_on_owner' && question ? [{ id: question.question_id, step }] : []
  })
}

function useSources(userId: string) {
  const queryClient = useQueryClient()
  const { getToken } = useAuth()
  const approvals: Source<SessionSummary, HeldMessage> = {
    listKey: sessionsQueryKey(userId),
    waiting: () => waitingSessions(queryClient.getQueryData(sessionsQueryKey(userId))),
    idOf: session => session.session_id,
    key: (id, build) => [...recordKey(id), 'held', build],
    read: (id, signal) => readHeldMessages(id, getToken, signal).catch(noneIfDeleted),
  }
  const questions: Source<RoomHistoryItem, PendingQuestion> = {
    listKey: roomHistoryQueryKey(userId),
    waiting: () => waitingChats(queryClient.getQueryData(roomHistoryQueryKey(userId))),
    idOf: chat => chat.conversation_id,
    key: (id, build) => ['hitl-pending', id, build],
    read: async (id, signal) => {
      try {
        return pendingQuestions((await fetchPendingHitlRequests(id, getToken, signal)).requests)
      } catch (error) {
        return noneIfDeleted(error)
      }
    },
  }
  return { approvals, questions }
}

const has = (items: { id: string }[] | undefined, id: string) => Boolean(items?.some(item => item.id === id))

/** The newer reads of a group's cards, and whether something waits that is not in it. */
function useLaterReads<Row, Item extends { id: string }>(
  source: Source<Row, Item>, group: Group<Row, Item> | undefined, build = 0, listed: Row[] | undefined,
) {
  const queryClient = useQueryClient()
  const cards = group?.cards ?? []
  const reads = useQueries({
    queries: cards.map(({ row, first }) => {
      const queryKey = source.key(source.idOf(row), build)
      return {
        queryKey,
        queryFn: async ({ signal }: { signal: AbortSignal }) => {
          const before = queryClient.getQueryData<Item[]>(queryKey)
          const items = await limited(stop => source.read(source.idOf(row), stop), LIMIT_MS, signal)
          // The number follows the card.
          if (before?.some(({ id }) => !has(items, id))) void queryClient.invalidateQueries({ queryKey: source.listKey, exact: true })
          return items
        },
        initialData: typeof first === 'string' ? undefined : first,
        refetchOnMount: false,
        refetchOnWindowFocus: true,
        refetchInterval: POLL_MS,
        retry: false,
        staleTime: 0,
        gcTime: 0,
      }
    }),
  })
  const shown = new Set(cards.map(card => source.idOf(card.row)))
  const more = Boolean(group) && (
    Boolean(listed?.some(row => !shown.has(source.idOf(row))))
    || cards.some(({ first }, index) => first !== 'failed' && reads[index].data?.some(({ id }) => first === 'gone' || !has(first, id)))
  )
  /** The rows that wait by their own read; a chat can have left its list. */
  const waiting = () => cards.flatMap(({ row }, index) => reads[index].data?.length ? [row] : [])
  return { reads, more, waiting }
}

export function CountBadge({ children }: { children: ReactNode }) {
  return <span className="inline-flex h-[19px] min-w-[19px] items-center justify-center rounded-[5px] bg-status-warning-soft px-[5px] font-sans text-xs leading-none font-medium tracking-normal text-status-warning">{children}</span>
}

const DIMMED = 'opacity-55'

function CardFrame({ title, picture, line, dots, over = false, children }: {
  title: string
  picture: ReactNode
  line: ReactNode
  dots?: ReactNode
  /** Nothing in it waits any more. */
  over?: boolean
  children: ReactNode
}) {
  return (
    <li aria-label={title} className="flex flex-col gap-3 border-b pb-[22px]">
      <div className="flex items-center gap-3">
        <div className={cn('size-[34px] shrink-0', over && DIMMED)}>{picture}</div>
        <div className="min-w-0 flex-1">
          <p className={cn('truncate font-medium text-foreground', over && DIMMED)}>{title}</p>
          <div className="truncate text-[13px] text-muted-foreground">{line}</div>
        </div>
        {dots ? <div className={cn(over && DIMMED)}>{dots}</div> : null}
      </div>
      {children}
    </li>
  )
}

/** The last line of a card: its link, and at the right what can be done. As high as buttons, also with a result in their place. */
function Foot({ href, link, children }: { href: string; link: string; children?: ReactNode }) {
  return (
    <div className="relative flex min-h-[34px] items-center justify-between gap-4 max-md:min-h-11">
      <Button asChild variant="link" className="h-auto shrink-0 p-0 font-normal max-md:min-h-11"><Link href={href} prefetch={false}>{link}</Link></Button>
      {children}
    </div>
  )
}

function Retry({ onRetry }: { onRetry: () => Promise<void> }) {
  const [reading, setReading] = useState(false)
  return (
    <Button
      variant="secondary"
      size="console"
      className="aria-disabled:cursor-not-allowed aria-disabled:opacity-50"
      aria-disabled={reading}
      onClick={() => {
        if (reading) return
        setReading(true)
        void onRetry().finally(() => setReading(false))
      }}
    >
      Retry
    </Button>
  )
}

/** In place of what the first read of a card did not bring. */
function Unread({ gone, text, onRetry }: { gone: string | null; text: string; onRetry: () => Promise<void> }) {
  if (gone) return <p role="status">{gone}</p>
  return <div className="flex items-center gap-3"><p>{text}</p><Retry onRetry={onRetry} /></div>
}

interface CardProps<Row, Item> {
  row: Row
  first: Card<Row, Item>['first']
  /** What waits by the latest read. */
  latest: Item[] | undefined
  now: number
  resultOf: (id: string, latest: Item[] | undefined) => Result | null
  onSending: (id: string, sending: boolean) => void
  onEnd: (id: string, result: Result) => void
  onRetry: () => Promise<void>
}

function ApprovalCard({ row: session, first, latest, now, resultOf, onSending, onEnd, onRetry }: CardProps<SessionSummary, HeldMessage>) {
  const queryClient = useQueryClient()
  const id = session.session_id
  const agentId = (typeof first === 'string' ? null : first[0].step.agent_id) ?? session.agents[0]?.agent_id ?? id
  return (
    <CardFrame
      title={sessionName(session)}
      picture={(
        <Avatar className="size-full rounded-lg bg-secondary">
          <AvatarImage src={getAgentAvatarUri(agentId)} alt="" />
        </Avatar>
      )}
      line={`${sessionClientName(session)}, ${formatAgo(session.last_activity_at, now)}`}
      dots={<MessageDots session={session} />}
      over={first === 'gone' || (first !== 'failed' && first.every(message => resultOf(message.id, latest)))}
    >
      {typeof first === 'string' ? (
        <Foot href={routes.session(id)} link="View session">
          <Unread gone={first === 'gone' ? MESSAGE_GONE : null} text="This message couldn't load." onRetry={onRetry} />
        </Foot>
      ) : (
        <div className="flex flex-col gap-[22px]">
          {first.map(message => {
            const [box] = messageEntries(message.step, session.client)
            if (box.kind !== 'box') return null
            const result = resultOf(message.id, latest)
            return (
              <div key={message.id} className="flex flex-col gap-3">
                <div className={cn('flex flex-col gap-3 wrap-anywhere', result && DIMMED)}>
                  <p className="whitespace-pre-wrap">{box.question?.text}</p>
                  {/* Whole: nobody approves a text they cannot see. */}
                  <blockquote className="flex flex-col gap-[5px] rounded-[9px] bg-background px-[15px] py-3 text-foreground">
                    {box.content.map((part, index) => <ContentPart key={index} part={part} />)}
                  </blockquote>
                  {box.files.length ? (
                    <ul aria-label="Files" className="flex flex-wrap gap-2">
                      {box.files.map(entry => <li key={entry.file.file_id} className="min-w-0"><FileChip entry={entry} /></li>)}
                    </ul>
                  ) : null}
                </div>
                <Foot href={routes.sessionMessage(id, message.step.step_id)} link="View session">
                  {result ? <p role="status">{result === 'gone' ? MESSAGE_GONE : RESULT[result]}</p> : (
                    // Its failure text stands in the space below, so that it moves no button.
                    <div className="[&>div]:mt-0 [&>p]:absolute [&>p]:top-full [&>p]:right-0 [&>p]:mt-0 [&>p]:text-[13px]">
                      <RuleDecision
                        sessionId={id}
                        questionId={message.id}
                        onAnswer={() => onSending(message.id, true)}
                        onEnd={ended => onEnd(message.id, ended)}
                        refresh={() => {
                          onSending(message.id, false)
                          return refreshSession(queryClient, id)
                        }}
                      />
                    </div>
                  )}
                </Foot>
              </div>
            )
          })}
        </div>
      )}
    </CardFrame>
  )
}

function QuestionCard({ row: chat, question, latest, now, resultOf, onSending, onEnd }: Omit<CardProps<RoomHistoryItem, PendingQuestion>, 'first' | 'onRetry'> & {
  question: PendingQuestion
}) {
  const queryClient = useQueryClient()
  const { getToken } = useAuth()
  const { conversation_id: chatId } = chat
  const { id } = question
  const box = useRef<HTMLDivElement>(null)
  // As high as the form was when it was sent, so that nothing below it moves.
  const [height, setHeight] = useState<number>()

  // The card waits only for its own read.
  const refresh = async () => {
    void queryClient.invalidateQueries({ queryKey: ROOM_HISTORY_QUERY_KEY })
    await queryClient.invalidateQueries({ queryKey: ['hitl-pending', chatId] })
  }
  const send = async (action: () => Promise<unknown>, result: Result) => {
    setHeight(box.current?.getBoundingClientRect().height)
    onSending(id, true)
    try {
      await action()
      onEnd(id, result)
      void refresh()
    } catch (error) {
      const read = refresh()
      // Something changed: the read says whether the question still waits.
      if (error instanceof ApiError && error.status === 409) await read
      throw error
    } finally {
      onSending(id, false)
    }
  }
  const submit = async (_interactionId: string, answers: HitlBatchAnswer[], clientRequestId?: string) => {
    // The chat in this tab may be sending an answer already.
    const release = acquireHitlSubmissionFence(chatId, id)
    try {
      await send(() => respondToHitlBatch(chatId, id, answers, clientRequestId, getToken), 'sent')
    } finally {
      release()
    }
  }
  const reject = async () => {
    const { version } = latest?.find(item => item.id === id) ?? question
    try {
      await send(() => cancelHitl(chatId, id, version, question.hitls[0].clientRequestId ?? '', getToken), 'rejected')
    } catch {
      toast.error("Hybro couldn't confirm the rejection. Try again.")
    }
  }

  const result = resultOf(id, latest)
  return (
    <CardFrame
      title={chat.title}
      picture={<ChatPicture />}
      line={result === 'gone' ? <span role="status">{QUESTION_GONE}</span> : `Hybro Chat, ${formatAgo(question.askedAt ?? chat.last_activity_at, now)}`}
      over={result !== null}
    >
      <div ref={box} style={{ minHeight: height }} className="flex flex-col">
        {result && result !== 'gone' ? (
          <p role="status" className="flex grow items-center justify-center rounded-xl border bg-card p-4">{RESULT[result]}</p>
        ) : (
          // Its failure text stands in the space beside "Open chat", so that it moves nothing.
          <div
            inert={result === 'gone'}
            className={cn('relative [&_p[role=alert]]:absolute [&_p[role=alert]]:top-full [&_p[role=alert]]:right-0 [&_p[role=alert]]:left-24 [&_p[role=alert]]:mt-1.5 [&_p[role=alert]]:text-right [&_p[role=alert]]:text-[13px] [&_p[role=alert]]:leading-snug', result && [DIMMED, '[&_p[role=alert]]:hidden'])}
          >
            <HitlResponseBar whole hitls={question.hitls} onSubmit={submit} onCancel={reject} onRefresh={refresh} />
          </div>
        )}
      </div>
      <Foot href={routes.room(chatId)} link="Open chat" />
    </CardFrame>
  )
}

function ChatPicture() {
  return <span className="flex size-full items-center justify-center rounded-lg bg-secondary text-muted-foreground"><MessageCircle className="size-[17px]" strokeWidth={1.6} aria-hidden="true" /></span>
}

function GroupSection({ title, failed, onRetry, children }: { title: string; failed: boolean; onRetry: () => Promise<void>; children: ReactNode[] }) {
  if (!failed && !children.length) return null
  return (
    <section aria-label={title}>
      <h3 className="mb-2.5 text-xs/[1.5] text-muted-foreground">{title}</h3>
      {failed ? <div className="mb-2.5 flex items-center gap-3"><p role="alert">{`${title} couldn't load.`}</p><Retry onRetry={onRetry} /></div> : null}
      <ul>{children}</ul>
    </section>
  )
}

/** The cards of new content: from the list as it is now, and the rows that are known to wait. */
async function newGroup<Row extends { last_activity_at: string }, Item>(
  queryClient: QueryClient, source: Source<Row, Item>, known: Row[], limit: number, signal: AbortSignal,
): Promise<Group<Row, Item>> {
  const end = Date.now() + LIMIT_MS
  await limited(() => queryClient.refetchQueries({ queryKey: source.listKey, exact: true }), LIST_LIMIT_MS, signal).catch(() => undefined)
  const listed = source.waiting()
  const knownIds = known.map(source.idOf)
  const rows = [...new Map([...known, ...(listed ?? [])].map(row => [source.idOf(row), row])).values()]
    .sort((a, b) => Date.parse(b.last_activity_at) - Date.parse(a.last_activity_at))
    .filter((row, index) => index < limit || knownIds.includes(source.idOf(row)))
  const cards = await Promise.all(rows.map(async (row): Promise<Card<Row, Item>> => {
    const first = await limited(stop => source.read(source.idOf(row), stop), end - Date.now(), signal).catch(() => 'failed' as const)
    return { row, first }
  }))
  if (cards.some(({ first }) => !first.length)) void queryClient.invalidateQueries({ queryKey: source.listKey, exact: true })
  return { failed: !listed, cards }
}

let builds = 0

/**
 * What waits for the owner, to answer over any page. It keeps what it opened
 * with, so no button moves or changes under the owner's hand: a card that is
 * over stays with its result, and new ones come with "Show more".
 */
export function NotificationsPane({ userId, approvals, questions, count, bell }: {
  userId: string
  /** What the lists say now; undefined without a list. */
  approvals: SessionSummary[] | undefined
  questions: RoomHistoryItem[] | undefined
  count: number
  bell: RefObject<HTMLButtonElement | null>
}) {
  const queryClient = useQueryClient()
  const sources = useSources(userId)
  const setOpen = useNotificationsStore(state => state.setOpen)
  const [content, setContent] = useState<Content | null>(null)
  const held = useLaterReads(sources.approvals, content?.approvals, content?.build, approvals)
  const asked = useLaterReads(sources.questions, content?.questions, content?.build, questions)

  // By the id of the question, so that they hold over new content.
  const [results, setResults] = useState<Record<string, Result>>({})
  const [sending, setSending] = useState<Record<string, boolean>>({})
  const onSending = (id: string, value: boolean) => setSending(all => ({ ...all, [id]: value }))
  // An own answer that was saved is known, whatever a second one then gets.
  const onEnd = (id: string, result: Result) => setResults(all => result === 'gone' && all[id] ? all : { ...all, [id]: result })
  const resultOf = (id: string, latest: { id: string }[] | undefined): Result | null =>
    results[id] ?? (!sending[id] && latest && !has(latest, id) ? 'gone' : null)

  const running = useRef<AbortController | null>(null)
  /** Reads everything anew. `quiet` leaves what shows until it is there. */
  const build = async (limit: number, quiet = false) => {
    running.current?.abort()
    const controller = new AbortController()
    running.current = controller
    const [waitingSessions, waitingChats] = [held.waiting(), asked.waiting()]
    if (!quiet) setContent(null)
    const [newApprovals, newQuestions] = await Promise.all([
      newGroup(queryClient, sources.approvals, waitingSessions, limit, controller.signal),
      newGroup(queryClient, sources.questions, waitingChats, limit, controller.signal),
    ])
    if (controller.signal.aborted) return
    running.current = null
    setContent({ build: ++builds, limit, at: Date.now(), approvals: newApprovals, questions: newQuestions })
  }
  const start = useEffectEvent(() => { void build(PAGE) })
  useEffect(() => {
    start()
    return () => running.current?.abort()
  }, [])

  const more = held.more || asked.more
  const noCard = content !== null && [...content.approvals.cards, ...content.questions.cards].every(({ first }) => !first.length)
  const failed = content !== null && (content.approvals.failed || content.questions.failed)
  const cameBack = Boolean((content?.approvals.failed && approvals) || (content?.questions.failed && questions))
  // Without a card there is nothing that new content could move.
  const goOn = noCard && (more || cameBack)
  const buildByItself = useEffectEvent(() => { if (content && !running.current) void build(content.limit + PAGE, true) })
  useEffect(() => {
    if (goOn) buildByItself()
  }, [goOn, content])

  const pane = useRef<HTMLDivElement>(null)
  const [opener] = useState(() => document.activeElement)
  // What had the focus can go with a result or with new content. If nothing
  // else took it, the pane gets it.
  const focused = useRef<Element | null>(null)
  useEffect(() => {
    const last = focused.current
    if (!last || (last.isConnected && !last.closest('[inert]'))) return
    focused.current = null
    // An inert element loses the focus only with the next frame.
    if (document.activeElement === document.body || document.activeElement === last) pane.current?.focus({ preventScroll: true })
  })

  const setFirst = <Name extends 'approvals' | 'questions'>(name: Name, index: number, first: Content[Name]['cards'][number]['first']) => setContent(current => (
    current && { ...current, [name]: { ...current[name], cards: current[name].cards.map((card, at) => at === index ? { ...card, first } : card) } }
  ))
  const retryCard = async <Item,>(read: UseQueryResult<Item[]>, key: QueryKey, set: (first: Item[] | 'gone') => void) => {
    // Not one that started before the click.
    await queryClient.cancelQueries({ queryKey: key })
    const { data, isError } = await read.refetch()
    if (data && !isError) set(data.length ? data : 'gone')
  }
  const retryAll = () => build(content?.limit ?? PAGE)

  const now = Math.max(content?.at ?? 0, ...[...held.reads, ...asked.reads].map(read => read.dataUpdatedAt))
  const shared = { now, resultOf, onSending, onEnd }
  return (
    <SidePane
      ref={pane}
      title="Notifications"
      badge={count ? <CountBadge>{count}</CountBadge> : null}
      onClose={() => setOpen(false)}
      returnFocus={() => {
        if (document.activeElement && document.activeElement !== document.body) return
        const back = opener instanceof HTMLElement && opener !== document.body && opener.isConnected ? opener : bell.current
        back?.focus()
      }}
      footer={more && !noCard ? (
        <Button variant="secondary" size="console" onFocus={event => { focused.current = event.currentTarget }} onClick={() => { void build((content?.limit ?? 0) + PAGE) }}>
          Show more
        </Button>
      ) : null}
    >
      <div
        className="flex flex-col gap-6 text-sm/[1.5]"
        onFocus={event => { focused.current = event.target }}
        onBlur={event => { if (event.relatedTarget && !event.currentTarget.contains(event.relatedTarget)) focused.current = null }}
        onClick={(event: MouseEvent<HTMLElement>) => {
          // Not a link in a window over the pane, and not one that opens a new tab.
          const link = event.currentTarget.contains(event.target as Node) && (event.target as Element).closest('a')
          if (link && !event.metaKey && !event.ctrlKey && !event.shiftKey && !event.altKey) setOpen(false)
        }}
      >
        {noCard && !failed && !more ? (
          <p className="flex items-center gap-[9px] text-[13px] text-muted-foreground"><CircleCheck className="size-4 text-status-online" strokeWidth={1.6} aria-hidden="true" />Nothing is waiting for you.</p>
        ) : (
          <p className="text-[13px] text-muted-foreground">These wait for you: messages your rules hold, and questions from agents in your chats.</p>
        )}
        {content ? (
          <div className="flex flex-col gap-11 empty:hidden">
            <GroupSection title="Approvals" failed={content.approvals.failed} onRetry={retryAll}>
              {content.approvals.cards.flatMap(({ row, first }, index) => {
                const read = held.reads[index]
                const id = row.session_id
                return first.length ? [(
                  <ApprovalCard
                    key={id}
                    row={row}
                    first={first}
                    latest={read.data}
                    onRetry={() => retryCard(read, sources.approvals.key(id, content.build), items => setFirst('approvals', index, items))}
                    {...shared}
                  />
                )] : []
              })}
            </GroupSection>
            <GroupSection title="Questions from your chats" failed={content.questions.failed} onRetry={retryAll}>
              {content.questions.cards.flatMap(({ row, first }, index) => {
                const read = asked.reads[index]
                const id = row.conversation_id
                if (typeof first !== 'string') return first.map(question => <QuestionCard key={question.id} row={row} question={question} latest={read.data} {...shared} />)
                return [(
                  <CardFrame key={id} title={row.title} picture={<ChatPicture />} line={`Hybro Chat, ${formatAgo(row.last_activity_at, now)}`} over={first === 'gone'}>
                    <Foot href={routes.room(id)} link="Open chat">
                      <Unread
                        gone={first === 'gone' ? QUESTION_GONE : null}
                        text="This question couldn't load."
                        onRetry={() => retryCard(read, sources.questions.key(id, content.build), items => setFirst('questions', index, items))}
                      />
                    </Foot>
                  </CardFrame>
                )]
              })}
            </GroupSection>
          </div>
        ) : (
          <div role="status" aria-label="Loading" className="flex flex-col gap-3">
            <Skeleton className="h-10" />
            <Skeleton className="h-24" />
          </div>
        )}
      </div>
    </SidePane>
  )
}
