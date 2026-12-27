// One message of a session (the API calls it a Step) as a conversation: boxes of
// what was said, and lines for what happened between them.
import type { SessionClient, SessionFile, SessionStep, SessionStepItem, SessionStepQuestion } from '@/lib/api/session'
import { formatSessionDuration, HYBRO_CHAT_CLIENT_ID, isCanceled, sessionClientName } from '@/lib/session-format'

/** The client id of a request without a token. */
export const NO_TOKEN_CLIENT_ID = 'no_token'

/** A file of the session, with who added it and when. */
export interface FileEntry {
  file: SessionFile
  by: string
  at: string | null
}

export type Content =
  | { type: 'text' | 'markdown'; text: string }
  | { type: 'items'; items: SessionStepItem[] }
  /** Our own words for something the record does not hold. */
  | { type: 'missing'; text: string }

/** What one side said. */
export interface Box {
  kind: 'box'
  key: string
  side: 'client' | 'agent' | 'owner'
  name: string
  note: string | null
  at: string | null
  /** The agent a sent message goes to. */
  to: string | null
  content: Content[]
  files: FileEntry[]
  look: 'plain' | 'held' | 'working' | 'failed'
  /** The rule's question of a held message. */
  question: { id: string; text: string } | null
}

/** What happened. */
export interface Line {
  kind: 'line'
  key: string
  text: string
  at: string | null
  tone: 'plain' | 'bad' | 'client'
}

export type Entry = Box | Line

// Why a message failed, as the owner reads it. A reason that is not a code is
// the run's own summary and is shown as it is; an unknown code is not shown.
const FAILURE_TEXT: Record<string, string> = {
  budget_exhausted: 'This message used up its execution budget.',
  time_limit_exceeded: 'This message ran over its time limit.',
  run_not_started: 'This message never started.',
  question_expired: 'The client did not answer in time.',
  question_limit_reached: 'The agent asked too many questions.',
  agent_question_unusable: 'The agent asked a question that Hybro could not use.',
  file_not_accepted: 'The agent does not accept the type of a file.',
  file_not_found: 'A file of this message is no longer available.',
  file_store_unavailable: 'Hybro could not read or store a file.',
  agent_file_unusable: 'The agent returned a file that Hybro could not keep.',
  agent_not_found: 'The agent was not found.',
  agent_unavailable: 'The agent is not available.',
  subnet_not_found: 'The group was not found.',
  forbidden: 'Hybro did not allow access to the group.',
  internal_error: 'This message could not be completed.',
  interrupted: 'Hybro stopped while the agent was working.',
  record_unreadable: 'Hybro could not read this message.',
  agent_card_transport_unavailable: 'The agent’s card could not be fetched.',
  agent_card_invalid: 'The agent’s card is not valid.',
  agent_sign_in_required: 'The agent requires a sign-in, which Hybro does not support yet.',
  agent_address_refused: 'The agent’s card points to an address that Hybro does not allow.',
  skill_not_found: 'The agent does not have this skill.',
  agent_failed: 'The agent failed the task.',
  agent_rejected: 'The agent rejected the task.',
  agent_canceled: 'The agent canceled the task.',
  agent_expired: 'The agent’s task expired.',
  agent_task_lost: 'The agent no longer has this task. Send the message again.',
  agent_task_unfinished: 'Hybro did not get the end of the agent’s task.',
  delivery_uncertain: 'The connection failed during the send. The agent may have received the message.',
  agent_error_response: 'The agent answered with an error.',
  agent_reply_too_large: 'The agent’s reply is too long.',
  agent_call_error: 'The agent call failed.',
}

function failureText(reason: string | null): string {
  if (reason && Object.hasOwn(FAILURE_TEXT, reason)) return FAILURE_TEXT[reason]
  return !reason || /^[a-z0-9_:]+$/.test(reason) ? 'The message failed.' : reason
}

// Characters that do not show, and marks past the first two on one character,
// which could draw over other text.
const HIDDEN = /[\p{Cc}\p{Cf}\p{Co}\p{Cs}\p{Cn}\p{Zl}\p{Zp}\u034f\u115f\u1160\u2800\u3164\uffa0\ufe00-\ufe0f\u{e0100}-\u{e01ef}]/u
const MARK = /\p{M}/u
const MARKS_SHOWN = 2

/**
 * A text as the owner decides on it, with nothing in it hidden: the same as
 * `visible_text` in backend/approval/text.py, which cleans the rule's question.
 */
export function visibleText(text: string): string {
  let shown = ''
  let marks = 0
  for (const char of text.replaceAll('\r\n', '\n')) {
    marks = MARK.test(char) ? marks + 1 : 0
    if (marks > MARKS_SHOWN || (char !== '\n' && char !== '\t' && HIDDEN.test(char))) shown += '?'
    else shown += /\p{Zs}/u.test(char) ? ' ' : char
  }
  return shown.replace(/\n(?:[^\S\n]*\n){2,}/g, '\n\n')
}

const text = (value: string): Content => ({ type: 'text', text: value })
const missing = (value: string): Content => ({ type: 'missing', text: value })

function box(key: string, side: Box['side'], name: string, rest: Partial<Box>): Box {
  return { kind: 'box', key, side, name, note: null, at: null, to: null, content: [], files: [], look: 'plain', question: null, ...rest }
}
function line(key: string, words: string, at: string | null, tone: Line['tone'] = 'plain'): Line {
  return { kind: 'line', key, text: words, at, tone }
}

function answerer(question: SessionStepQuestion, step: SessionStep, client: string): { side: Box['side']; name: string } {
  if (question.answered_by === 'owner') return { side: 'owner', name: 'You' }
  if (question.answered_by !== 'client') return { side: 'owner', name: 'Someone' }
  const known = step.client_id !== null && question.answered_by_client_id === step.client_id
  return { side: 'client', name: known ? client : 'A client' }
}

/** One message as boxes and lines, in the order of time. */
export function messageEntries(step: SessionStep, sessionClient: SessionClient): Entry[] {
  const client = sessionClientName({ client: sessionClient })
  // "No token" is no name, so a sentence says "the client".
  const unnamed = sessionClient.client_id === NO_TOKEN_CLIENT_ID
  const agent = step.agent_name ?? 'The agent'
  const agentInText = step.agent_name ?? 'the agent'
  const { state, reason, finished_at: end } = step
  const key = (part: string) => `${step.step_id}:${part}`

  const held = state === 'waiting_on_owner'
    ? step.questions.find(question => question.asked_by === 'system' && question.outcome === 'pending')
    : undefined
  const asSent = held ? visibleText : (value: string) => value
  const filesBy = (files: SessionFile[], by: string, at: string | null): FileEntry[] => files.map(file => ({ file, by, at }))

  const entries: Entry[] = [box(key('sent'), 'client', client, {
    at: step.sent_at,
    to: step.agent_name && asSent(step.agent_name),
    content: [step.prompt ? text(asSent(step.prompt)) : missing('The text of this message is not available.')],
    files: filesBy(step.files.map(file => ({ ...file, name: asSent(file.name) })), unnamed ? 'The client' : client, step.sent_at),
    look: held ? 'held' : 'plain',
    question: held ? { id: held.question_id, text: held.items[0]?.text ?? '' } : null,
  })]

  for (const question of step.questions) {
    const { question_id: id, outcome, resolved_at: at } = question
    if (question.asked_by === 'system') {
      if (outcome === 'answered' && state !== 'rejected') entries.push(line(key(id), 'You approved this message', at))
      // Any other end of a rule's question is the end of the message, below.
      continue
    }
    entries.push(box(key(id), 'agent', agent, { note: 'asked a question', at: question.asked_at, content: [{ type: 'items', items: question.items }] }))
    if (outcome === 'pending') {
      const waiting = sessionClient.client_id === HYBRO_CHAT_CLIENT_ID ? 'Waiting for your answer in Chat' : `Waiting for ${unnamed ? 'the client' : client} to answer`
      if (!end) entries.push(line(key(`${id}:end`), waiting, null, 'client'))
    } else if (outcome === 'answered') {
      const { side, name } = answerer(question, step, client)
      entries.push(box(key(`${id}:end`), side, name, {
        note: 'answered',
        at,
        content: [question.answers.length ? { type: 'items', items: question.answers }
          : missing(question.prompt_type === 'sign_in' ? 'The answer to a sign-in is not stored' : 'The answer is not available.')],
      }))
    } else {
      entries.push(line(key(`${id}:end`), outcome === 'expired' ? 'Nobody answered' : 'The question was canceled', at))
    }
  }

  const neverSaw = `so ${agentInText} never saw it`
  if (state === 'working') {
    entries.push(box(key('end'), 'agent', agent, { look: 'working' }))
  } else if (state === 'completed') {
    const files = filesBy(step.reply_files, agent, end)
    entries.push(box(key('end'), 'agent', agent, {
      note: step.duration_ms === null ? null : `took ${formatSessionDuration(step.duration_ms)}`,
      at: end,
      // A reply can be files alone.
      content: step.result ? [{ type: 'markdown', text: step.result }] : files.length ? [] : [missing('The reply is not available.')],
      files,
    }))
  } else if (state === 'denied') {
    entries.push(line(key('end'), `Your permissions denied this message, ${neverSaw}`, end, 'bad'))
  } else if (state === 'rejected') {
    entries.push(line(key('end'), `You rejected this message, ${neverSaw}`, end, 'bad'))
  } else if (state === 'closed') {
    entries.push(line(key('end'), `The session was closed before ${agentInText} answered`, end))
  } else if (state === 'failed' && isCanceled(reason)) {
    entries.push(line(key('end'), reason === 'canceled:client_canceled'
      ? `${unnamed ? 'The client' : client} canceled this message`
      : 'This message was canceled', end))
  } else if (state === 'failed' && reason === 'question_expired' && step.questions.at(-1)?.asked_by === 'system') {
    entries.push(line(key('end'), `You did not answer in time, ${neverSaw}`, end, 'bad'))
  } else if (state === 'failed') {
    entries.push(box(key('end'), 'agent', agent, {
      note: 'could not finish',
      at: end,
      content: [text(failureText(reason)), ...(step.agent_message ? [text(`${agent} said: ${step.agent_message}`)] : [])],
      look: 'failed',
    }))
  }
  return entries
}

/** Whether "Find in session" keeps this box. */
export function boxHolds(entry: Box, words: string): boolean {
  if (entry.look === 'working') return false
  return [
    entry.name,
    entry.to ? `@${entry.to}` : '',
    entry.question?.text ?? '',
    ...entry.content.flatMap(part => part.type === 'items' ? part.items.flatMap(item => [item.label ?? '', item.text]) : [part.text]),
    ...entry.files.map(({ file }) => file.name),
  ].join('\n').toLowerCase().includes(words.toLowerCase())
}

/** Every file of the messages once, with who added it first. */
export function sessionFiles(steps: SessionStep[], client: SessionClient): FileEntry[] {
  const files = new Map<string, FileEntry>()
  for (const entry of steps.flatMap(step => messageEntries(step, client))) {
    if (entry.kind !== 'box') continue
    for (const added of entry.files) if (!files.has(added.file.file_id)) files.set(added.file.file_id, added)
  }
  return [...files.values()]
}
