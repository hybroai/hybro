'use client'

import { useCallback, useEffect, useLayoutEffect, useRef, useState, useSyncExternalStore, type ReactNode } from 'react'
import Link from 'next/link'
import { useRouter } from 'next/navigation'
import { useMutation, useQuery, useQueryClient } from '@tanstack/react-query'
import { ArrowLeft, Bot, Check, Copy, Loader2 } from 'lucide-react'
import { toast } from 'sonner'
import {
  AlertDialog,
  AlertDialogAction,
  AlertDialogCancel,
  AlertDialogContent,
  AlertDialogDescription,
  AlertDialogFooter,
  AlertDialogHeader,
  AlertDialogTitle,
  AlertDialogTrigger,
} from '@/components/ui/alert-dialog'
import { Button } from '@/components/ui/button'
import { Skeleton } from '@/components/ui/skeleton'
import { HitlResponseBar, type HitlBatchAnswer, type HitlPromptView } from '@/components/composer/HitlResponseBar'
import { MarkdownContent } from '@/components/markdown-content'
import { StatusIndicator } from '@/components/status-indicator'
import {
  answerSessionQuestion,
  closeSession,
  deleteSession,
  getSessionRecord,
  getSessionSteps,
  type SessionFile,
  type SessionRecord,
  type SessionState,
  type SessionStep,
  type SessionStepItem,
  type SessionStepQuestion,
  type SessionSteps,
  type SessionStepsQuery,
  type SessionWaitingQuestion,
} from '@/lib/api/session'
import { useRoomFile } from '@/hooks/useRoomFile'
import { ApiError } from '@/lib/api-client'
import { useAuth } from '@/lib/auth'
import { getAgentAvatarUri } from '@/lib/agent-avatar'
import { getFileIcon } from '@/lib/file-icon-utils'
import { routes } from '@/lib/routes'
import { formatSessionDuration, formatSessionTime, sessionAgentNames, sessionClientLabel, sessionClientName } from '@/lib/session-format'
import { ClientLabel } from './client-label'
import { SESSION_LIST_QUERY_STORAGE_KEY, sessionName } from '@/lib/session-list-state'
import { SESSION_STATUS, sessionStatus } from '@/lib/status'
import { cn } from '@/lib/utils'

const ACTIVE_POLL_MS = 4_000
const IDLE_POLL_MS = 20_000
const LONG_REPLY_CHARS = 600
const LONG_REPLY_LINES = 8

// The ticket opens on the newest Steps and loads earlier ones on request; past
// the backend's largest page it reads every Step.
const STEPS_PAGE = 50
const STEPS_MAX_PAGE = 200

// What the next steps read asks for: the newest page; every Step from the
// oldest loaded one (anchor), so loaded Steps never slide out; a bigger newest
// page (earlier); or every Step (all).
type StepsRequest =
  | { mode: 'newest' }
  | { mode: 'anchored'; since: string }
  | { mode: 'earlier'; limit: number }
  | { mode: 'all' }
type LoadedSteps = SessionSteps & { mode: StepsRequest['mode'] }

const NEWEST: StepsRequest = { mode: 'newest' }

function stepsQuery(request: StepsRequest): SessionStepsQuery | undefined {
  switch (request.mode) {
    case 'newest': return { limit: STEPS_PAGE }
    case 'anchored': return { since: request.since }
    case 'earlier': return { limit: request.limit }
    case 'all': return undefined
  }
}

// In the order the backend picks a session's state from its Steps.
const ACTIVE_STATES: SessionState[] = ['waiting_on_owner', 'waiting_on_client', 'working']
const isActive = (state: SessionState) => ACTIVE_STATES.includes(state)

// The status to show: an open session with a Step that still reads active is
// not over, whatever the record of another moment says.
function shownState(record: SessionRecord, steps: SessionStep[]): SessionState {
  if (record.state === 'closed' || isActive(record.state)) return record.state
  return ACTIVE_STATES.find(state => steps.some(step => step.state === state)) ?? record.state
}

// How soon to read again. The record and its Steps are two reads, so one can
// miss a change that the other has: until they agree, both poll as for an
// active session. An idle session reads as its newest Step, or open with none.
function pollMs(record: SessionRecord | undefined, steps: SessionStep[] | undefined): number {
  if (!record) return IDLE_POLL_MS
  if (isActive(record.state) || steps?.some(step => isActive(step.state))) return ACTIVE_POLL_MS
  if (!steps || record.state === 'closed') return IDLE_POLL_MS
  return record.state === (steps.at(-1)?.state ?? 'open') ? IDLE_POLL_MS : ACTIVE_POLL_MS
}

function isStepNotFound(error: unknown): boolean {
  if (!(error instanceof ApiError) || error.status !== 404) return false
  const detail = (error.details as { detail?: { code?: unknown } } | undefined)?.detail
  return detail?.code === 'step_not_found'
}

const recordKey = (sessionId: string) => ['session-record', sessionId] as const
const stepsKey = (sessionId: string) => ['session-steps', sessionId] as const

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

// ── Record ──────────────────────────────────────────────────────────────

type Actor = 'client' | 'agent' | 'owner'

// A registered agent shows its own avatar; the external client, or an
// agent the session no longer lists, shows a generic agent avatar.
function Avatar({ actor, agentId }: { actor: Actor; agentId?: string }) {
  if (actor === 'agent' && agentId) {
    return (
      // eslint-disable-next-line @next/next/no-img-element -- generated data URI
      <img
        data-avatar={agentId}
        src={getAgentAvatarUri(agentId)}
        alt=""
        className="size-8 shrink-0 rounded-lg"
      />
    )
  }
  if (actor === 'owner') {
    return (
      <span
        data-avatar="owner"
        aria-hidden="true"
        className="flex size-8 shrink-0 items-center justify-center rounded-full bg-secondary text-xs font-semibold text-foreground"
      >
        You
      </span>
    )
  }
  return (
    <span
      data-avatar="external-agent"
      aria-hidden="true"
      className="flex size-8 shrink-0 items-center justify-center rounded-lg bg-muted text-muted-foreground"
    >
      <Bot className="size-4" />
    </span>
  )
}

function Entry({ lineId, actor, agentId, name, action, at, children }: {
  lineId?: string
  actor: Actor
  agentId?: string
  name: string
  action: ReactNode
  at: string | null
  children?: ReactNode
}) {
  return (
    <li className="flex gap-3">
      <Avatar actor={actor} agentId={agentId} />
      <div className="flex min-w-0 flex-1 flex-col gap-1.5 pt-1.5">
        <p id={lineId} className="text-sm leading-5">
          <span className="font-medium">{name}</span>{' '}
          <span className="text-muted-foreground">{action}</span>
          {at ? (
            <>
              <span aria-hidden="true" className="text-muted-foreground"> · </span>
              <time dateTime={at} className="text-xs text-muted-foreground">{formatSessionTime(at)}</time>
            </>
          ) : null}
        </p>
        {children ? <div className="min-w-0 text-sm leading-relaxed">{children}</div> : null}
      </div>
    </li>
  )
}

function Items({ items }: { items: SessionStepItem[] }) {
  if (items.length === 1 && !items[0].label) {
    return <p className="whitespace-pre-wrap">{items[0].text}</p>
  }
  return (
    <dl className="flex flex-col gap-2">
      {items.map((item, index) => (
        <div key={index} className="flex flex-col gap-0.5">
          {item.label ? <dt className="text-xs text-muted-foreground">{item.label}</dt> : null}
          <dd className="whitespace-pre-wrap">{item.text}</dd>
        </div>
      ))}
    </dl>
  )
}

function Reply({ text }: { text: string }) {
  const [expanded, setExpanded] = useState(false)
  const long = text.length > LONG_REPLY_CHARS || text.split('\n').length > LONG_REPLY_LINES
  return (
    <div className="flex flex-col gap-1.5">
      <div className={cn(long && !expanded && 'max-h-40 overflow-hidden')}>
        <MarkdownContent content={text} className="text-sm" />
      </div>
      {long ? (
        <Button variant="link" size="sm" className="h-auto w-fit p-0" onClick={() => setExpanded(value => !value)}>
          {expanded ? 'Show less' : 'Show full reply'}
        </Button>
      ) : null}
    </div>
  )
}

function FileButton({ file }: { file: SessionFile }) {
  const { download } = useRoomFile(file.file_id, false)
  const [downloading, setDownloading] = useState(false)
  const { icon: Icon } = getFileIcon(file.mime_type, file.name)
  return (
    <Button
      variant="outline"
      size="sm"
      aria-label={`Download ${file.name}`}
      title={file.name}
      className="max-w-full aria-disabled:cursor-not-allowed aria-disabled:opacity-50"
      // Not `disabled`, which drops the keyboard focus.
      aria-disabled={downloading}
      onClick={() => {
        if (downloading) return
        setDownloading(true)
        void download(file.name)
          .catch(() => toast.error(`Could not download ${file.name}`))
          .finally(() => setDownloading(false))
      }}
    >
      {downloading
        ? <Loader2 className="size-4 shrink-0 animate-spin motion-reduce:animate-none" aria-hidden="true" />
        : <Icon className="size-4 shrink-0 text-muted-foreground" aria-hidden="true" />}
      <span className="truncate">{file.name}</span>
    </Button>
  )
}

function Files({ label, files }: { label: string; files: SessionFile[] }) {
  if (!files.length) return null
  return (
    <ul aria-label={label} className="mt-1.5 flex flex-wrap gap-2">
      {files.map(file => <li key={file.file_id} className="min-w-0"><FileButton file={file} /></li>)}
    </ul>
  )
}

// What the record says when a Question ended without an answer.
const QUESTION_END: Partial<Record<SessionStepQuestion['outcome'], string>> = {
  canceled: 'The question was canceled.',
  expired: 'The question expired before anyone answered.',
}

// A run's failure code, as the owner reads it. A reason that is not a code is
// the run's own summary and is shown as it is; an unknown code is not shown.
const FAILURE_TEXT: Record<string, string> = {
  budget_exhausted: 'The run used up its execution budget.',
  time_limit_exceeded: 'The step ran over its time limit.',
  question_expired: 'You did not answer in time.',
  question_limit_reached: 'The agent asked too many questions.',
  agent_question_unusable: 'The agent asked a question that Hybro could not use.',
  file_not_accepted: 'The agent does not accept the type of a file.',
  file_not_found: 'A file of the request is no longer available.',
  file_store_unavailable: 'Hybro could not read or store a file.',
  agent_file_unusable: 'The agent returned a file that Hybro could not keep.',
  agent_not_found: 'The agent was not found.',
  agent_unavailable: 'The agent is not available.',
  subnet_not_found: 'The network was not found.',
  forbidden: 'Access to the network was refused.',
  internal_error: 'The run could not be completed.',
  interrupted: 'Hybro stopped while the agent was working.',
  record_unreadable: 'Hybro could not read this request.',
  agent_card_transport_unavailable: 'The agent’s card could not be fetched.',
  agent_card_invalid: 'The agent’s card is not valid.',
  agent_sign_in_required: 'The agent requires a sign-in, which Hybro does not support yet.',
  agent_address_refused: 'The agent’s card points to an address that Hybro does not allow.',
  skill_not_found: 'The agent does not have this skill.',
  agent_failed: 'The agent failed the task.',
  agent_rejected: 'The agent rejected the task.',
  agent_canceled: 'The agent canceled the task.',
  agent_expired: 'The agent’s task expired.',
  agent_task_lost: 'The agent no longer has this task. Send the request again.',
  agent_task_unfinished: 'Hybro did not get the end of the agent’s task.',
  delivery_uncertain: 'The connection failed during the send. The agent may have received the request.',
  agent_error_response: 'The agent answered with an error.',
  agent_reply_too_large: 'The agent’s reply is too long.',
  agent_call_error: 'The agent call failed.',
}

function failureText({ reason, questions }: SessionStep): string | null {
  if (!reason) return null
  if (reason === 'question_expired' && questions.at(-1)?.asked_by === 'agent') return 'The client did not answer in time.'
  if (FAILURE_TEXT[reason]) return FAILURE_TEXT[reason]
  return /^[a-z0-9_:]+$/.test(reason) ? null : reason
}

type Answerer = { actor: Actor, name: string, recorded: boolean }

// Who answered a Question: you, the session's client, another client, or
// not recorded (an answer written before the record said who answered).
function answerer(question: SessionStepQuestion, step: SessionStep, client: string): Answerer {
  if (question.answered_by === 'owner') return { actor: 'owner', name: 'You', recorded: true }
  if (question.answered_by === 'client') {
    const named = step.client_id != null && question.answered_by_client_id === step.client_id
    return { actor: 'client', name: named ? client : 'A client', recorded: true }
  }
  return { actor: 'owner', name: 'Someone', recorded: false }
}

function QuestionEntries({ question, step, agent, agentId, client, open }: {
  question: SessionStepQuestion
  step: SessionStep
  agent: string
  agentId?: string
  client: string
  open: boolean
}) {
  // A check rule asks the owner, an agent its client. So only a rule's question
  // is `open`: the bar below never answers an agent's.
  const byRule = question.asked_by === 'system'
  const asker = byRule ? 'owner' : 'agent'
  const askedBy = byRule ? 'Your check rules' : agent
  const entries: ReactNode[] = [
    <Entry
      key="asked"
      actor={asker}
      agentId={agentId}
      name={askedBy}
      action={open ? 'need your answer below' : byRule ? 'asked you' : 'asked the client'}
      at={question.asked_at}
    >
      {!open && question.items.length ? <Items items={question.items} /> : null}
      {!byRule && question.outcome === 'pending' ? <p className="mt-1.5 text-muted-foreground">Waiting for the client</p> : null}
    </Entry>,
  ]
  if (question.outcome === 'answered') {
    const by = answerer(question, step, client)
    entries.push(
      <Entry
        key="answered"
        actor={by.actor}
        name={by.name}
        action="answered"
        at={question.resolved_at}
      >
        {by.recorded ? null : <p className="text-xs text-muted-foreground">Who answered was not recorded.</p>}
        {question.answers.length ? <Items items={question.answers} /> : null}
        {question.prompt_type === 'sign_in' ? <p className="text-muted-foreground">Not stored</p> : null}
      </Entry>,
    )
  } else if (QUESTION_END[question.outcome]) {
    entries.push(
      <Entry key="ended" actor={asker} agentId={agentId} name={askedBy} action="got no answer" at={question.resolved_at}>
        <p className="text-muted-foreground">{QUESTION_END[question.outcome]}</p>
      </Entry>,
    )
  }
  return <>{entries}</>
}

function StepEntries({ step, lineId, client, answeredBelow }: {
  step: SessionStep
  // The id of the first entry's line, which names the Step.
  lineId: string
  client: string
  // The question the bar below answers, if any; several steps can wait at once.
  answeredBelow: string | null
}) {
  const agent = step.agent_name ?? 'The agent'
  const agentId = step.agent_id ?? undefined
  const after = step.duration_ms != null ? ` after ${formatSessionDuration(step.duration_ms)}` : ''
  const clientCanceled = step.state === 'failed' && step.reason === 'canceled:client_canceled'
  const canceled = step.state === 'failed' && (step.reason === 'canceled' || step.reason?.startsWith('canceled:'))
  return (
    <>
      <Entry lineId={lineId} actor="client" name={client} action={step.agent_name ? `asked ${step.agent_name}` : 'sent a request'} at={step.sent_at}>
        <p className="whitespace-pre-wrap">{step.prompt || 'Request text unavailable'}</p>
        {step.skill && step.skill !== step.agent_name ? <p className="text-xs text-muted-foreground">Skill: {step.skill}</p> : null}
        <Files label="Files sent" files={step.files} />
      </Entry>
      {step.questions.map(question => (
        <QuestionEntries
          key={question.question_id}
          question={question}
          step={step}
          agent={agent}
          agentId={agentId}
          client={client}
          open={question.outcome === 'pending' && question.question_id === answeredBelow}
        />
      ))}
      {step.state === 'completed' ? (
        <Entry actor="agent" agentId={agentId} name={agent} action={`replied${after}`} at={step.finished_at}>
          {step.result ? <Reply text={step.result} /> : <p className="text-muted-foreground">The reply is not available.</p>}
          <Files label="Files returned" files={step.reply_files} />
        </Entry>
      ) : step.state === 'denied' ? (
        <Entry actor="owner" name="Your check rules" action="denied this agent call" at={step.finished_at}>
          {step.reason ? <p className="text-muted-foreground">{step.reason}</p> : null}
        </Entry>
      ) : step.state === 'rejected' ? (
        // Only the owner refuses a call, at a check rule's question.
        <Entry actor="owner" name="You" action="rejected the request" at={step.finished_at} />
      ) : clientCanceled ? (
        <Entry actor="client" name={client} action="canceled the request" at={step.finished_at} />
      ) : canceled ? (
        <Entry actor="agent" agentId={agentId} name={agent} action={`stopped${after}; the request was canceled`} at={step.finished_at} />
      ) : step.state === 'failed' && step.reason === 'run_not_started' ? (
        <Entry actor="agent" agentId={agentId} name={agent} action="never started" at={null}>
          <p className="text-status-error">The request never started.</p>
        </Entry>
      ) : step.state === 'failed' ? (
        <Entry actor="agent" agentId={agentId} name={agent} action={`couldn't finish${after}`} at={step.finished_at}>
          <p className="text-status-error">{failureText(step) ?? 'The request failed.'}</p>
          {step.agent_message ? <p className="whitespace-pre-wrap text-muted-foreground">{`${agent} said: ${step.agent_message}`}</p> : null}
        </Entry>
      ) : step.state === 'closed' ? (
        <Entry actor="agent" agentId={agentId} name={agent} action="stopped; the session was closed" at={step.finished_at} />
      ) : step.state === 'working' ? (
        <Entry actor="agent" agentId={agentId} name={agent} action={<span className="inline-flex items-center gap-1.5">is working on it<Loader2 className="size-3.5 animate-spin motion-reduce:animate-none" aria-hidden="true" /></span>} at={null} />
      ) : null}
    </>
  )
}

// ── Details panel ───────────────────────────────────────────────────────

function Detail({ label, children }: { label: string; children: ReactNode }) {
  return (
    <div className="flex flex-col gap-1">
      <dt className="text-xs text-muted-foreground">{label}</dt>
      <dd className="min-w-0 text-sm">{children}</dd>
    </div>
  )
}

function CopySessionId({ value }: { value: string }) {
  const [copied, setCopied] = useState(false)
  return (
    <span className="flex min-w-0 items-center gap-1">
      <span className="min-w-0 truncate font-mono text-xs">{value}</span>
      <Button
        variant="ghost"
        size="iconSm"
        aria-label="Copy session ID"
        className="size-7 shrink-0"
        onClick={() => {
          void navigator.clipboard?.writeText(value).then(() => {
            setCopied(true)
            window.setTimeout(() => setCopied(false), 1500)
          })
        }}
      >
        {copied ? <Check aria-hidden="true" /> : <Copy aria-hidden="true" />}
      </Button>
    </span>
  )
}

function DetailsPanel({ record, requests, closing, onClose, deleting, onDelete }: {
  record: SessionRecord
  requests: number
  closing: boolean
  onClose: () => void
  deleting: boolean
  onDelete: () => void
}) {
  return (
    <aside aria-labelledby="session-details" className="flex h-fit min-w-0 flex-col gap-4 rounded-lg border p-4 lg:sticky lg:top-[calc(var(--topbar-height)+1.5rem)]">
      <h2 id="session-details" className="text-sm font-medium">Details</h2>
      <dl className="flex flex-col gap-3.5">
        <Detail label="Status"><StatusIndicator view={SESSION_STATUS[sessionStatus({ state: record.state, reason: record.reason, clientId: record.client.client_id })]} /></Detail>
        <Detail label="Client">{sessionClientName(record)}</Detail>
        {sessionClientLabel(record) ? (
          <Detail label="Client label"><ClientLabel label={sessionClientLabel(record)!} className="block text-sm" /></Detail>
        ) : null}
        <Detail label="Agents">{sessionAgentNames(record.agents) || 'None yet'}</Detail>
        <Detail label="Created"><time dateTime={record.opened_at}>{formatSessionTime(record.opened_at)}</time></Detail>
        <Detail label="Updated"><time dateTime={record.last_activity_at}>{formatSessionTime(record.last_activity_at)}</time></Detail>
        {record.closed_at ? (
          <Detail label="Closed"><time dateTime={record.closed_at}>{formatSessionTime(record.closed_at)}</time></Detail>
        ) : null}
        <Detail label="Requests">{requests}</Detail>
        <Detail label="Session ID"><CopySessionId value={record.session_id} /></Detail>
      </dl>
      {record.status === 'open' ? (
        <AlertDialog>
          <AlertDialogTrigger asChild>
            <Button variant="secondary" disabled={closing || deleting} className="w-full">
              {closing ? <Loader2 className="animate-spin" data-icon="inline-start" aria-hidden="true" /> : null}
              Close session
            </Button>
          </AlertDialogTrigger>
          <AlertDialogContent>
            <AlertDialogHeader>
              <AlertDialogTitle>Close this session?</AlertDialogTitle>
              <AlertDialogDescription>
                Any pending question or running request is canceled, and the client can no longer send messages here. The record stays available.
              </AlertDialogDescription>
            </AlertDialogHeader>
            <AlertDialogFooter>
              <AlertDialogCancel>Keep open</AlertDialogCancel>
              <AlertDialogAction onClick={onClose} variant="destructive">Close</AlertDialogAction>
            </AlertDialogFooter>
          </AlertDialogContent>
        </AlertDialog>
      ) : null}
      <AlertDialog>
        <AlertDialogTrigger asChild>
          <Button variant="destructive" disabled={deleting || closing} className="w-full">
            {deleting ? <Loader2 className="animate-spin" data-icon="inline-start" aria-hidden="true" /> : null}
            Delete session
          </Button>
        </AlertDialogTrigger>
        <AlertDialogContent>
          <AlertDialogHeader>
            <AlertDialogTitle>Delete this session?</AlertDialogTitle>
            <AlertDialogDescription>
              The session is closed first, so any pending question or running request is canceled. Then its messages, requests, replies, questions, answers and files are deleted. The data can&apos;t be recovered.
            </AlertDialogDescription>
          </AlertDialogHeader>
          <AlertDialogFooter>
            <AlertDialogCancel>Keep session</AlertDialogCancel>
            <AlertDialogAction onClick={onDelete} variant="destructive">Delete</AlertDialogAction>
          </AlertDialogFooter>
        </AlertDialogContent>
      </AlertDialog>
    </aside>
  )
}

// ── Page ────────────────────────────────────────────────────────────────

export function SessionRecordView({ sessionId }: { sessionId: string }) {
  const { getToken } = useAuth()
  const queryClient = useQueryClient()
  const router = useRouter()
  const backHref = useSyncExternalStore(noSubscription, listHref, () => routes.sessions)
  const cardRef = useRef<HTMLDivElement>(null)
  const scrolledToCard = useRef(false)
  // From the start of a delete until it fails, the reads stop and Close and
  // Delete stay disabled: a deleted session reads as not found, which would
  // show the error state before the page leaves, and a 404 that leaves must
  // not offer the buttons again while the page navigates.
  const [removing, setRemoving] = useState(false)

  const refetchInterval = () => pollMs(
    queryClient.getQueryData<SessionRecord>(recordKey(sessionId)),
    queryClient.getQueryData<LoadedSteps>(stepsKey(sessionId))?.steps,
  )
  const record = useQuery({
    queryKey: recordKey(sessionId),
    queryFn: ({ signal }) => getSessionRecord(sessionId, getToken, signal),
    refetchInterval,
    retry: false,
    enabled: !removing,
  })

  // The key never changes: what to ask for lives in refs the read reads, so
  // the loaded Steps stay in the query's data across every change.
  const requestRef = useRef<StepsRequest>(NEWEST)
  const anchorRef = useRef<string | null>(null)
  const mountedRef = useRef(true)
  const [loadingEarlier, setLoadingEarlier] = useState(false)
  useEffect(() => {
    mountedRef.current = true
    return () => { mountedRef.current = false }
  }, [])

  const steps = useQuery({
    queryKey: stepsKey(sessionId),
    queryFn: async ({ signal }): Promise<LoadedSteps> => {
      const request = requestRef.current
      // A read a refetch or an invalidation canceled writes nothing.
      const forget = (error: unknown) => {
        if (!signal.aborted && isStepNotFound(error)) {
          anchorRef.current = null
          requestRef.current = NEWEST
        }
      }
      let mode = request.mode
      let response: SessionSteps
      try {
        response = await getSessionSteps(sessionId, getToken, signal, stepsQuery(request))
      } catch (error) {
        if (request.mode === 'anchored') forget(error)
        throw error
      }
      const anchor = anchorRef.current
      if (request.mode === 'earlier' && anchor !== null && !response.steps.some(step => step.step_id === anchor)) {
        // More Steps were recorded since the last poll than the click asked
        // for: read from the anchor instead, so nothing loaded drops out.
        try {
          response = await getSessionSteps(sessionId, getToken, signal, { since: anchor })
        } catch (error) {
          forget(error)
          throw error
        }
        mode = 'anchored'
      }
      if (!signal.aborted && mode !== 'all' && response.steps.length > 0) {
        anchorRef.current = response.steps[0].step_id
        requestRef.current = { mode: 'anchored', since: response.steps[0].step_id }
      }
      return { ...response, mode }
    },
    enabled: record.data !== undefined && !removing,
    refetchInterval,
    // Leaving the ticket drops its Steps: a new mount starts from the newest.
    gcTime: 0,
  })

  const sessionSteps = steps.data?.steps ?? []
  const canLoadEarlier = steps.data !== undefined && steps.data.mode !== 'all'
    && steps.data.total_steps > steps.data.steps.length

  const loadEarlier = async () => {
    const limit = sessionSteps.length + STEPS_PAGE
    const request: StepsRequest = limit > STEPS_MAX_PAGE ? { mode: 'all' } : { mode: 'earlier', limit }
    const errorsBefore = steps.errorUpdateCount
    setLoadingEarlier(true)
    requestRef.current = request
    const result = await steps.refetch()
    if (!mountedRef.current) return
    setLoadingEarlier(false)
    // Retries ask for the same read; only its final failure is reported, and
    // not when a not-found anchor already sent the next read to the newest.
    if (result.status === 'error' && result.errorUpdateCount > errorsBefore && requestRef.current === request) {
      requestRef.current = anchorRef.current !== null ? { mode: 'anchored', since: anchorRef.current } : NEWEST
      toast.error("Earlier steps couldn't load. Try again.")
    }
  }

  // Keep the reader's place when earlier Steps are added above: find the Step
  // that was first, and scroll by how far it moved. Steps are found through a
  // map, never a selector built from a client's free-text id.
  const stepElements = useRef(new Map<string, HTMLElement>())
  const firstStep = useRef<{ id: string; top: number } | null>(null)
  const firstStepId = sessionSteps[0]?.step_id ?? null
  useLayoutEffect(() => {
    const previous = firstStep.current
    if (previous && previous.id !== firstStepId) {
      const element = stepElements.current.get(previous.id)
      if (element) {
        const moved = element.getBoundingClientRect().top + window.scrollY - previous.top
        if (moved) window.scrollBy(0, moved)
      }
    }
    const first = firstStepId !== null ? stepElements.current.get(firstStepId) : undefined
    firstStep.current = first && firstStepId !== null
      ? { id: firstStepId, top: first.getBoundingClientRect().top + window.scrollY }
      : null
  })
  const waiting = record.data?.waiting_question
  const deciding = waiting != null
  const prompts: HitlPromptView[] = waiting ? [{
    hitlId: waiting.question_id,
    interactionId: waiting.question_id,
    source: 'system',
    prompt: waiting.text,
    promptType: 'approval',
    lifecycleState: 'open',
  }] : []

  // Open on the question when the session is waiting for the owner, once the
  // Steps above it are there.
  useEffect(() => {
    if (!deciding || steps.isLoading || scrolledToCard.current) return
    scrolledToCard.current = true
    cardRef.current?.scrollIntoView?.({ block: 'center' })
  }, [deciding, steps.isLoading])

  // An answer given here removes the focused button. If nothing else took the
  // focus since, the next question's bar takes it, else the answered Step.
  const answered = useRef<SessionWaitingQuestion | null>(null)
  const waitingId = waiting?.question_id ?? null
  useEffect(() => {
    const question = answered.current
    answered.current = null
    if (!question || document.activeElement !== document.body) return
    if (waitingId !== null) cardRef.current?.scrollIntoView?.({ block: 'center' })
    else stepElements.current.get(question.step_id)?.focus({ preventScroll: true })
  }, [waitingId])

  // Stable: the bar refreshes again whenever this changes.
  const refresh = useCallback(async () => {
    await Promise.all([
      queryClient.invalidateQueries({ queryKey: recordKey(sessionId) }),
      queryClient.invalidateQueries({ queryKey: stepsKey(sessionId) }),
      queryClient.invalidateQueries({ queryKey: ['sessions'] }),
    ])
  }, [queryClient, sessionId])

  const answer = async (questionId: string, [{ answer: decision }]: HitlBatchAnswer[]) => {
    answered.current = waiting ?? null
    try {
      await answerSessionQuestion(sessionId, questionId, decision === 'Approve' ? 'approve' : 'refuse', getToken)
    } catch (error) {
      if (error instanceof ApiError && error.status === 409) {
        // Decided elsewhere, or over: the record says what happened.
        void refresh()
        throw error
      }
      if (answered.current?.question_id === questionId) answered.current = null
      // The question stays open here; if the answer was saved after all, the
      // next one is a 409.
      throw new Error("The answer couldn't be saved. Try again.")
    }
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
  const leave = (message: string) => {
    toast.success(message)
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

  const back = (
    <Link href={backHref} className="inline-flex w-fit items-center gap-1.5 text-sm text-muted-foreground hover:text-foreground">
      <ArrowLeft className="size-4" aria-hidden="true" />Inbox
    </Link>
  )

  if (record.isLoading) {
    return (
      <div className="flex flex-col gap-4 px-6 py-6 max-md:px-3" aria-label="Loading session">
        {back}
        <Skeleton className="h-8 w-80" />
        <Skeleton className="h-24 w-full max-w-3xl" />
      </div>
    )
  }
  // A later read that fails keeps what the page shows, unless the session is gone.
  if (!record.data || (record.error instanceof ApiError && record.error.status === 404)) {
    return (
      <div className="flex flex-col gap-4 px-6 py-6 max-md:px-3">
        {back}
        <p className="text-sm text-muted-foreground">This session was not found.</p>
      </div>
    )
  }

  const data = record.data
  return (
    <div className="flex flex-col gap-4 px-6 py-6 max-md:px-3">
      {back}
      {/* The ticket keeps the reader's place itself when earlier Steps load. */}
      <div className="grid items-start gap-6 break-words [overflow-anchor:none] lg:grid-cols-[minmax(0,1fr)_18rem]">
        <section aria-labelledby="session-title" className="flex min-w-0 max-w-3xl flex-col gap-6">
          {/* The status line sits out of flow in the gap under the title, so it never moves the Steps. */}
          <div className="relative">
            <h1 id="session-title" className="font-title text-[29px] leading-tight">{sessionName(data)}</h1>
            {steps.isError && steps.data ? (
              <p role="status" className="absolute right-0 top-full mt-1 text-xs text-muted-foreground">Couldn&apos;t refresh. Retrying.</p>
            ) : null}
          </div>
          {steps.isLoading ? (
            <Skeleton className="h-24 w-full" />
          ) : steps.isError && !steps.data ? (
            <p className="text-sm text-status-error">The record couldn&apos;t load. It refreshes automatically.</p>
          ) : sessionSteps.length === 0 ? (
            <p className="text-sm text-muted-foreground">No requests yet.</p>
          ) : (
            <>
              {canLoadEarlier ? (
                <Button
                  variant="secondary"
                  size="sm"
                  className="w-fit"
                  disabled={loadingEarlier}
                  onClick={() => { void loadEarlier() }}
                >
                  {loadingEarlier ? <Loader2 className="animate-spin" data-icon="inline-start" aria-hidden="true" /> : null}
                  Show earlier steps
                </Button>
              ) : null}
              <ol aria-label="Session record" className="flex flex-col gap-6">
                {sessionSteps.map((step, index) => (
                  <li
                    key={step.step_id}
                    ref={element => {
                      if (element) stepElements.current.set(step.step_id, element)
                      return () => { stepElements.current.delete(step.step_id) }
                    }}
                    tabIndex={-1}
                    aria-labelledby={`session-step-${index}`}
                    className="flex flex-col gap-6 outline-none"
                  >
                    {index > 0 ? <hr className="border-border" /> : null}
                    <ol className="flex flex-col gap-6">
                      <StepEntries
                        step={step}
                        lineId={`session-step-${index}`}
                        client={sessionClientName(data)}
                        answeredBelow={waiting?.question_id ?? null}
                      />
                    </ol>
                  </li>
                ))}
              </ol>
            </>
          )}
          {waiting ? (
            <div ref={cardRef}>
              <HitlResponseBar key={waiting.question_id} hitls={prompts} onSubmit={answer} onRefresh={refresh} keepOutsideFocus />
            </div>
          ) : null}
        </section>
        <DetailsPanel
          record={{ ...data, state: shownState(data, sessionSteps) }}
          requests={steps.data?.total_steps ?? 0}
          closing={close.isPending}
          onClose={() => close.mutate()}
          deleting={removing}
          onDelete={() => remove.mutate()}
        />
      </div>
    </div>
  )
}
