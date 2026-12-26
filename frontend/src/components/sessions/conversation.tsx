'use client'

import { memo, useEffect, useLayoutEffect, useMemo, useRef, useState, type MouseEvent, type ReactNode, type RefObject } from 'react'
import { Check, X } from 'lucide-react'
import { MarkdownContent } from '@/components/markdown-content'
import { StatusIndicator } from '@/components/status-indicator'
import { Button } from '@/components/ui/button'
import { ApiError } from '@/lib/api-client'
import { answerSessionQuestion, type SessionClient, type SessionStep } from '@/lib/api/session'
import { useAuth } from '@/lib/auth'
import { getFileIcon } from '@/lib/file-icon-utils'
import { messageEntries, type Box, type Content, type FileEntry, type Line } from '@/lib/session-conversation'
import { formatFileSize, formatMessageTime, sessionClientName } from '@/lib/session-format'
import { cn } from '@/lib/utils'
import { FileWindow } from './file-window'

const BADGE: Record<Box['side'], string> = {
  client: 'bg-client-badge-soft text-client-badge',
  agent: 'bg-status-running-soft text-status-running',
  owner: 'bg-secondary text-foreground',
}
const BORDER: Record<Box['look'], string> = {
  plain: '',
  working: '',
  held: 'border-status-warning',
  failed: 'border-status-error',
}
const LINE: Record<Line['tone'], string> = {
  plain: 'text-muted-foreground',
  bad: 'text-status-error',
  client: 'text-status-client',
}

function Time({ at, today }: { at: string | null; today: string }) {
  return at ? <time dateTime={at} className="text-muted-foreground tabular-nums">{formatMessageTime(at, today)}</time> : null
}

function EventLine({ line, today }: { line: Pick<Line, 'text' | 'tone' | 'at'>; today: string }) {
  return (
    <p className="text-center">
      <span className={cn('inline-flex flex-wrap justify-center gap-x-2 gap-y-0.5 rounded-lg bg-muted px-[11px] py-[3px] text-[12.5px]', LINE[line.tone])}>
        {line.text}
        <Time at={line.at} today={today} />
      </span>
    </p>
  )
}

export function ContentPart({ part }: { part: Content }) {
  switch (part.type) {
    // What a client or an agent wrote, as it was sent.
    case 'text': return <p className="whitespace-pre-wrap">{part.text}</p>
    case 'missing': return <p className="text-muted-foreground">{part.text}</p>
    case 'markdown': return (
      <MarkdownContent
        content={part.text}
        collapseJsonCodeBlocks={false}
        className="text-[13.5px] leading-[1.55] break-words [&_li::marker]:text-muted-foreground [&_li:last-child]:mb-0 [&_li]:mb-[5px] [&_ol:last-child]:mb-0 [&_p]:mb-[5px] [&_ul]:ml-[18px] [&_ul:last-child]:mb-0"
      />
    )
    case 'items': return part.items.map((item, index) => (
      <div key={index}>
        {item.label ? <p className="text-xs text-muted-foreground">{item.label}</p> : null}
        <p className="whitespace-pre-wrap">{item.text}</p>
      </div>
    ))
  }
}

export function FileChip({ entry }: { entry: FileEntry }) {
  const { file } = entry
  const { icon: Icon } = getFileIcon(file.mime_type, file.name)
  return (
    <FileWindow entry={entry}>
      <button type="button" className="inline-flex max-w-full cursor-pointer items-center gap-[7px] rounded-md bg-muted px-2.5 py-1 text-left text-[13px] leading-normal hover:bg-accent max-md:min-h-11">
        <Icon className="size-3.5 shrink-0" aria-hidden="true" />
        <span className="min-w-0 wrap-anywhere">{file.name}</span>
        <span className="shrink-0 text-xs text-muted-foreground">{formatFileSize(file.size_bytes)}</span>
      </button>
    </FileWindow>
  )
}

/** Refuse and Approve for the question of a rule. */
export function RuleDecision({ sessionId, questionId, onAnswer, onEnd, refresh }: {
  sessionId: string
  questionId: string
  /** Called before the answer is sent. */
  onAnswer: () => void
  /** Called when the question is over: answered here, or gone because of something else. */
  onEnd?: (result: 'approve' | 'refuse' | 'gone') => void
  /** Reads the session again, after every answer. */
  refresh: () => Promise<void>
}) {
  const { getToken } = useAuth()
  const [off, setOff] = useState(false)
  const [failed, setFailed] = useState(false)

  const decide = async (event: MouseEvent, answer: 'approve' | 'refuse') => {
    // The second click of a double click may land on the next message, which
    // moved up under the pointer.
    if (off || event.detail > 1) return
    setOff(true)
    setFailed(false)
    onAnswer()
    try {
      await answerSessionQuestion(sessionId, questionId, answer, getToken)
      onEnd?.(answer)
      // The buttons stay off until a read shows the result.
      await refresh()
    } catch (error) {
      if (error instanceof ApiError && error.status === 409) {
        // Decided elsewhere: the read says how.
        onEnd?.('gone')
        await refresh()
      } else {
        // Nobody knows whether it was saved: a read tells, or a second click.
        setFailed(true)
        void refresh()
      }
      setOff(false)
    }
  }

  // `aria-disabled` and not `disabled`, which drops the keyboard focus.
  const button = 'w-[104px] aria-disabled:cursor-not-allowed aria-disabled:opacity-50'
  return (
    <>
      {failed ? <p role="alert" className="mt-2 text-status-error">Hybro couldn&apos;t confirm your answer. Try again.</p> : null}
      <div className="mt-2.5 flex flex-wrap justify-end gap-2">
        <Button variant="destructive" size="console" className={button} aria-disabled={off} onClick={event => { void decide(event, 'refuse') }}>
          <X aria-hidden="true" />Refuse
        </Button>
        <Button size="console" className={button} aria-disabled={off} onClick={event => { void decide(event, 'approve') }}>
          <Check aria-hidden="true" />Approve
        </Button>
      </div>
    </>
  )
}

const FOLDED = 76

/** Shows the top of a long text, and the rest on request. */
function Fold({ children }: { children: ReactNode }) {
  const text = useRef<HTMLDivElement>(null)
  const [long, setLong] = useState(false)
  const [open, setOpen] = useState(false)
  useLayoutEffect(() => {
    const element = text.current!
    const observer = new ResizeObserver(() => setLong(element.offsetHeight > FOLDED))
    observer.observe(element)
    return () => observer.disconnect()
  }, [])
  return (
    <>
      {/* A link that takes the focus must be seen. */}
      <div
        onFocus={() => setOpen(true)}
        className={cn(!open && 'max-h-[76px] overflow-hidden', !open && long && '[mask-image:linear-gradient(#000_45%,transparent)]')}
      >
        <div ref={text}>{children}</div>
      </div>
      {long ? (
        <Button variant="link" className="mt-1.5 h-auto p-0 font-normal max-md:-mt-0.5 max-md:-mb-2 max-md:min-h-11" aria-expanded={open} onClick={() => setOpen(!open)}>
          {open ? 'Show less' : 'Show more'}
        </Button>
      ) : null}
    </>
  )
}

function MessageBox({ box, today, short, marked, sessionId, onAnswer, refresh }: {
  box: Box
  today: string
  short: boolean
  marked: boolean
  sessionId: string
  onAnswer: () => void
  refresh: () => Promise<void>
}) {
  const content = (
    <div className="flex flex-col gap-[5px]">
      {box.content.map((part, index) => <ContentPart key={index} part={part} />)}
    </div>
  )
  return (
    <div>
      <p className="mb-[7px] flex flex-wrap items-center gap-x-[9px] gap-y-1 text-[12.5px]">
        <span className={cn('min-w-0 rounded-md px-2 py-0.5 wrap-anywhere', BADGE[box.side])}>{box.name}</span>
        {box.note ? <span className="text-muted-foreground">{box.note}</span> : null}
        <Time at={box.at} today={today} />
      </p>
      <div className={cn('rounded-[10px] border px-3.5 pt-[11px] pb-3 text-[13.5px] leading-[1.55] text-foreground wrap-anywhere', short ? 'bg-background' : 'bg-card', BORDER[box.look], marked && 'ring-2 ring-ring')}>
        {box.to ? <p className="mb-[3px] text-[13px] text-status-running">@{box.to}</p> : null}
        {/* Never a held one: nobody approves a text they cannot see. */}
        {short && !box.question ? <Fold>{content}</Fold> : content}
        {box.look === 'working' ? <StatusIndicator view={{ label: 'Working on it', tone: 'running' }} className="text-[13px]" /> : null}
        {box.files.length ? (
          <ul aria-label="Files" className={cn('flex flex-wrap gap-2', box.content.length && 'mt-2.5')}>
            {box.files.map(entry => <li key={entry.file.file_id} className="min-w-0"><FileChip entry={entry} /></li>)}
          </ul>
        ) : null}
        {box.question ? (
          <>
            <p className="mt-[9px] text-status-warning">{`Your rules hold this message. ${box.to ?? 'The agent'} has not seen it yet.`}</p>
            <p className="mt-[5px] whitespace-pre-wrap">{box.question.text}</p>
            <RuleDecision key={box.question.id} sessionId={sessionId} questionId={box.question.id} onAnswer={onAnswer} refresh={refresh} />
          </>
        ) : null}
      </div>
    </div>
  )
}

/** A message to show: its place in the whole session, and the indexes of the entries to keep, as "0,2"; null keeps everything. */
export interface ShownMessage {
  step: SessionStep
  number: number
  only: string | null
}

interface MessageContext {
  sessionId: string
  client: SessionClient
  /** The day (`toDateString`) whose times show without a date. */
  today: string
  refresh: () => Promise<void>
  /** For the side pane: long texts fold. */
  short?: boolean
  /** Each message's element, by its id. */
  elements?: RefObject<Map<string, HTMLElement>>
}

// Memoized, because every poll and every key in the find box draws the page again.
const Message = memo(function Message({ step, number, only, sessionId, client, today, refresh, short = false, elements, marked }: ShownMessage & MessageContext & { marked: boolean }) {
  const element = useRef<HTMLLIElement | null>(null)
  const entries = useMemo(() => messageEntries(step, client), [step, client])

  // An answer given here removes the focused button. If nothing else took the
  // focus since, the message gets it.
  const answeredHere = useRef(false)
  const held = entries.some(entry => entry.kind === 'box' && entry.question)
  useEffect(() => {
    if (held || !answeredHere.current) return
    answeredHere.current = false
    if (document.activeElement === document.body) element.current?.focus({ preventScroll: true })
  }, [held])

  const kept = only?.split(',').map(Number)
  const sent = entries[0]
  return (
    <li
      ref={node => {
        element.current = node
        if (node) elements?.current.set(step.step_id, node)
        return () => { elements?.current.delete(step.step_id) }
      }}
      tabIndex={-1}
      aria-label={`Message ${number}, ${sessionClientName({ client })} to ${(sent.kind === 'box' && sent.to) || 'an agent'}`}
      className="flex flex-col gap-[18px] outline-none"
    >
      {entries.map((entry, index) => {
        if (kept && !kept.includes(index)) return null
        return entry.kind === 'line' ? <EventLine key={entry.key} line={entry} today={today} /> : (
          <MessageBox
            key={entry.key}
            box={entry}
            today={today}
            short={short}
            marked={marked && index === 0}
            sessionId={sessionId}
            onAnswer={() => { answeredHere.current = true }}
            refresh={refresh}
          />
        )
      })}
    </li>
  )
})

/** The messages of a session, with what came back for each. */
export function Conversation({ messages, marked = null, closedAt = null, ...context }: MessageContext & {
  messages: ShownMessage[]
  /** The message that a jump went to. */
  marked?: string | null
  closedAt?: string | null
}) {
  return (
    <>
      {messages.length ? (
        <ol aria-label="Session record" className="flex flex-col gap-[18px]">
          {messages.map(message => <Message key={message.step.step_id} {...message} {...context} marked={marked === message.step.step_id} />)}
        </ol>
      ) : null}
      {closedAt ? <EventLine line={{ text: 'The session was closed', at: closedAt, tone: 'plain' }} today={context.today} /> : null}
    </>
  )
}
