// Owner-side session API: list, read the record and its Steps, answer a check
// rule's question, close, delete.
import { getApiUrl } from '../utils'
import { apiDelete, apiGet, apiPost } from '../api-client'

export type SessionState =
  | 'open'
  | 'completed'
  | 'working'
  | 'waiting_on_owner'
  | 'waiting_on_client'
  | 'rejected'
  | 'denied'
  | 'failed'
  | 'closed'

export interface SessionAgent {
  agent_id: string
  name: string | null
}

/** The client a session came from; `no_token` for a request without a token. */
export interface SessionClient {
  client_id: string
  name: string
  has_token: boolean
}

/** One message of a session in the owner's list. */
export interface SessionSummaryStep {
  step_id: string
  /** Its place in the session, from 1; a gap is the messages left out. */
  number: number
  agent_id: string | null
  state: SessionState
  reason: string | null
}

export interface SessionSummary {
  session_id: string
  /** The caller's label; null when a client token opened the session without one. */
  client_label: string | null
  client: SessionClient
  /** The first message, set when the session opened; null for older sessions. */
  title?: string | null
  agents: SessionAgent[]
  state: SessionState
  /** The error code, `canceled:<who>`, or the rule's text. */
  reason: string | null
  paused_agent_id: string | null
  conversation_id: string | null
  opened_at: string
  last_activity_at: string
  closed_at: string | null
  /** Every message of the session. */
  total_steps: number
  /** Oldest first: all up to 10; above that the ones that matter, at most 20. */
  steps: SessionSummaryStep[]
}

export interface SessionListResponse {
  sessions: SessionSummary[]
  /** True when more sessions match than the 100 most recently active listed. */
  has_more: boolean
  /** Every session that fits the filters. */
  total: number
  /** Send it as `before` for the next older sessions; null when there are none. */
  next_cursor: string | null
}

/** A check rule's question that waits for the owner: its text, then the prompt. */
export interface SessionWaitingQuestion {
  question_id: string
  step_id: string
  asked_at: string
  text: string
}

export interface SessionRecord {
  session_id: string
  state: SessionState
  paused_agent_id: string | null
  reason: string | null
  agents: SessionAgent[]
  opened_at: string
  last_activity_at: string
  client_label: string | null
  client: SessionClient
  title?: string | null
  status: 'open' | 'closed'
  conversation_id: string | null
  closed_at: string | null
  /** The oldest one; its Step may be older than the loaded Steps. */
  waiting_question: SessionWaitingQuestion | null
}

export type QuestionOutcome = 'pending' | 'answered' | 'canceled' | 'expired'

export interface SessionStepItem {
  /** The question's short header, when it has one. */
  label: string | null
  text: string
}

export interface SessionStepQuestion {
  question_id: string
  /** `agent`, or `system` for a check rule's question. */
  asked_by: string | null
  /** `approval` for a check rule's; else `information`, `permission` or `sign_in`. */
  prompt_type: string | null
  asked_at: string | null
  items: SessionStepItem[]
  outcome: QuestionOutcome
  resolved_at: string | null
  // Empty for an answered sign-in: its answer is not stored.
  answers: SessionStepItem[]
  // Who answered an answered Question; null when it was not answered or the
  // record does not say.
  answered_by: 'owner' | 'client' | null
  // The client that answered, when answered_by is 'client'.
  answered_by_client_id: string | null
}

/** A File of the Session: one its client added, or one an agent returned. */
export interface SessionFile {
  file_id: string
  name: string
  mime_type: string
  size_bytes: number
}

/** One prompt from a client for one agent, with its result. */
export interface SessionStep {
  step_id: string
  client_id: string | null
  prompt: string
  /** The files the client pointed the Step at. */
  files: SessionFile[]
  agent_id: string | null
  agent_name: string | null
  skill: string | null
  chosen_by: 'named'
  state: SessionState
  reason: string | null
  /** The agent's own words on why it did not succeed. */
  agent_message: string | null
  result: string | null
  /** The files the agent returned. */
  reply_files: SessionFile[]
  sent_at: string
  started_at: string | null
  finished_at: string | null
  duration_ms: number | null
  questions: SessionStepQuestion[]
}

export interface SessionSteps {
  session_id: string
  steps: SessionStep[]
  /** Every Step of the session; the ones left out are older than `steps`. */
  total_steps: number
}

/** An agent that got a message in one of these days. */
export interface UsageAgent {
  agent_id: string
  /** Sessions with one of its messages. */
  sessions: number
  /** Those where one of its messages completed or failed, and where one failed. */
  finished: number
  failed: number
  last_session_at: string
  sessions_by_day: number[]
  /** By how the session ended, not only this agent's messages. */
  failed_by_day: number[]
}

export interface UsageClient {
  client_id: string
  sessions: number
  finished: number
  failed: number
  agents: { agent_id: string; sessions: number; last_session_at: string }[]
}

/** The messages a check rule decided about; what it allowed is not known. */
export interface UsageRule {
  rule_id: string
  asked: number
  waiting: number
  refused: number
  denied: number
}

/** The sessions last active in the last 30 days, today included. Who has no row had nothing in these days. */
export interface SessionUsage {
  /** The start of the first day. */
  since: string
  /** 30 dates without a zone ("2026-12-26"), today last. */
  days: string[]
  sessions: number
  /** Completed or failed. */
  finished: number
  failed: number
  sessions_by_day: number[]
  failed_by_day: number[]
  agents: UsageAgent[]
  clients: UsageClient[]
  rules: UsageRule[]
}

export interface SessionQuestionAnswered {
  session_id: string
  question_id: string
  answer: 'approve' | 'refuse'
  status: 'accepted'
}

export interface SessionClosed {
  session_id: string
  status: 'open' | 'closed'
}

export interface SessionDeleted {
  session_id: string
  status: 'deleted'
}

const sessionUrl = (sessionId: string, suffix = '') =>
  getApiUrl(`sessions/${encodeURIComponent(sessionId)}${suffix}`)

function withQuery(url: string, params: URLSearchParams): string {
  const query = params.toString()
  return query ? `${url}?${query}` : url
}

/** What the owner's list holds; a session must fit every filter given. */
export interface SessionListFilters {
  clientIds?: readonly string[]
  /** At most 100: sessions with a message to any of them. */
  agentIds?: readonly string[]
  /** Sessions with a message that this check rule denied or asked about. */
  ruleId?: string
  /** A time with its zone: sessions last active then or later. */
  activeSince?: string
  /** Sessions that the usage read counts as failed. Give `activeSince` with it. */
  failed?: boolean
}

/** The owner's list, or with `before` (a `next_cursor`) an older page of it. */
export function listSessions(
  getToken?: () => Promise<string | null>,
  signal?: AbortSignal,
  options: SessionListFilters & { before?: string } = {},
): Promise<SessionListResponse> {
  const params = new URLSearchParams()
  for (const id of options.clientIds ?? []) params.append('client_id', id)
  for (const id of options.agentIds ?? []) params.append('agent_id', id)
  if (options.ruleId) params.set('rule_id', options.ruleId)
  if (options.activeSince) params.set('active_since', options.activeSince)
  if (options.failed) params.set('failed', 'true')
  if (options.before) params.set('before', options.before)
  return apiGet<SessionListResponse>(withQuery(getApiUrl('sessions'), params), getToken, signal)
}

/** The figures of the last 30 days, by the days of an IANA time zone. */
export function getSessionUsage(
  timeZone: string,
  getToken?: () => Promise<string | null>,
  signal?: AbortSignal,
): Promise<SessionUsage> {
  return apiGet<SessionUsage>(withQuery(getApiUrl('sessions/usage'), new URLSearchParams({ time_zone: timeZone })), getToken, signal)
}

export function getSessionRecord(
  sessionId: string,
  getToken?: () => Promise<string | null>,
  signal?: AbortSignal,
): Promise<SessionRecord> {
  return apiGet<SessionRecord>(sessionUrl(sessionId, '/record'), getToken, signal)
}

/** The newest `limit` Steps, or the Step `since` and every later one; never both. */
export type SessionStepsQuery = { limit: number; since?: never } | { since: string; limit?: never }

/** The session's Steps, oldest first; without a query, every Step. */
export function getSessionSteps(
  sessionId: string,
  getToken?: () => Promise<string | null>,
  signal?: AbortSignal,
  options?: SessionStepsQuery,
): Promise<SessionSteps> {
  const params = new URLSearchParams()
  if (options?.limit !== undefined) params.set('limit', String(options.limit))
  if (options?.since !== undefined) params.set('since', options.since)
  return apiGet<SessionSteps>(withQuery(sessionUrl(sessionId, '/steps'), params), getToken, signal)
}

/** Allow or refuse the agent call a check rule asked about. */
export function answerSessionQuestion(
  sessionId: string,
  questionId: string,
  answer: 'approve' | 'refuse',
  getToken?: () => Promise<string | null>,
): Promise<SessionQuestionAnswered> {
  return apiPost<SessionQuestionAnswered>(
    sessionUrl(sessionId, `/record/questions/${encodeURIComponent(questionId)}/answer`),
    { answer },
    getToken,
  )
}

/** Close the session as its owner; the client's own close route needs its token. */
export function closeSession(
  sessionId: string,
  getToken?: () => Promise<string | null>,
): Promise<SessionClosed> {
  return apiPost<SessionClosed>(sessionUrl(sessionId, '/record/close'), undefined, getToken)
}

/** Delete the session and all its data as its owner, permanently. */
export function deleteSession(
  sessionId: string,
  getToken?: () => Promise<string | null>,
): Promise<SessionDeleted> {
  return apiDelete<SessionDeleted>(sessionUrl(sessionId, '/record'), getToken)
}
