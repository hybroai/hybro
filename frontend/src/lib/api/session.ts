// Owner-side session API: list, read the record and its Steps, answer a check
// rule's question, close.
import { getApiUrl } from '../utils'
import { apiGet, apiPost } from '../api-client'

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

export interface SessionSummary {
  session_id: string
  /** The caller's label; null when a client token opened the session without one. */
  client_label: string | null
  client: SessionClient
  /** The first message, set when the session opened; null for older sessions. */
  title?: string | null
  agents: SessionAgent[]
  state: SessionState
  paused_agent_id: string | null
  conversation_id: string | null
  opened_at: string
  last_activity_at: string
  closed_at: string | null
}

export interface SessionListResponse {
  sessions: SessionSummary[]
  /** True when more sessions match than the 100 most recently active listed. */
  has_more: boolean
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
  /** Whether the session's agent questions wait for the owner or its client. */
  agent_questions: 'owner' | 'client'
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

/** How a Question ended. `unanswered`: the Step ended before anyone answered. */
export type QuestionOutcome =
  | 'pending'
  | 'answered'
  | 'canceled'
  | 'expired'
  | 'error'
  | 'unanswered'
  | 'with_client'
  | 'dropped'
  | 'replied'

export interface SessionStepItem {
  /** The question's short header, when it has one. */
  label: string | null
  text: string
}

export interface SessionStepQuestion {
  question_id: string
  /** `agent`, or `system` for a check rule's question. */
  asked_by: string | null
  prompt_type: string | null
  asked_at: string | null
  items: SessionStepItem[]
  outcome: QuestionOutcome
  resolved_at: string | null
  answers: SessionStepItem[]
  // Who answered an answered Question; null when it was not answered or the
  // record does not say.
  answered_by: 'owner' | 'client' | null
  // The client that answered, when answered_by is 'client'.
  answered_by_client_id: string | null
  // The answering client's claim that a person gave the answer.
  answered_by_person: boolean | null
  // The client's replies to the question, in order: a short summary of each,
  // or a fixed label for a sign-in request.
  replies: string[]
}

/** One prompt from a client for one agent, with its result. */
export interface SessionStep {
  step_id: string
  client_id: string | null
  prompt: string
  agent_id: string | null
  agent_name: string | null
  skill: string | null
  chosen_by: 'named'
  state: SessionState
  reason: string | null
  result: string | null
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

export interface SessionQuestionPassedOn {
  session_id: string
  step_id: string
  question_id: string
  client_request_id: string
  status: 'passed_on'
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

const sessionUrl = (sessionId: string, suffix = '') =>
  getApiUrl(`sessions/${encodeURIComponent(sessionId)}${suffix}`)

function withQuery(url: string, params: URLSearchParams): string {
  const query = params.toString()
  return query ? `${url}?${query}` : url
}

/** The owner's list; with `clientIds`, only those clients' sessions. */
export function listSessions(
  getToken?: () => Promise<string | null>,
  signal?: AbortSignal,
  options?: { clientIds?: readonly string[] },
): Promise<SessionListResponse> {
  const params = new URLSearchParams()
  for (const id of options?.clientIds ?? []) params.append('client_id', id)
  return apiGet<SessionListResponse>(withQuery(getApiUrl('sessions'), params), getToken, signal)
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
