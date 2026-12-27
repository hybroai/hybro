// The owner's check rules (backend `api_gateway/routes/rule_routes.py`).
// The list is ordered; the first rule that is on and matches decides.
import { getApiUrl } from '../utils'
import { ApiError, apiClient } from '../api-client'

/** What a check rule answers. `ask` holds the call for the owner's answer. */
export type RuleAnswer = 'allow' | 'deny' | 'ask'

export interface RuleView {
  rule_id: string
  kind: 'check'
  /** The one agent the rule matches; null for any agent. */
  agent_id: string | null
  answer: RuleAnswer
  /** A rule that is off never matches. */
  enabled: boolean
  created_at: string
  updated_at: string
}

export interface RuleList {
  rules: RuleView[]
}

/** The whole of a rule, as create and replace take it. */
export type RuleFields = Pick<RuleView, 'agent_id' | 'answer' | 'enabled'>

const ruleUrl = (ruleId: string) => getApiUrl(`rules/${encodeURIComponent(ruleId)}`)

export function listRules(signal?: AbortSignal): Promise<RuleList> {
  return apiClient<RuleList>(getApiUrl('rules'), { signal })
}

export function createRule(fields: RuleFields): Promise<RuleView> {
  return apiClient<RuleView>(getApiUrl('rules'), { method: 'POST', body: fields })
}

export function updateRule(ruleId: string, fields: RuleFields): Promise<RuleView> {
  return apiClient<RuleView>(ruleUrl(ruleId), { method: 'PUT', body: fields })
}

export function deleteRule(ruleId: string): Promise<void> {
  return apiClient<void>(ruleUrl(ruleId), { method: 'DELETE' })
}

/** Every rule's id, once each, in the new order. */
export function reorderRules(ruleIds: string[]): Promise<RuleList> {
  return apiClient<RuleList>(getApiUrl('rules/order'), { method: 'PUT', body: { rule_ids: ruleIds } })
}

export const RULES_CHANGED = 'Your permissions were changed somewhere else. Look at them again before you change one.'
export const UNFINISHED = 'Hybro could not finish this. The list shows what is stored now.'

function refusalCode({ details }: ApiError): unknown {
  const detail = typeof details === 'object' && details !== null && 'detail' in details ? details.detail : null
  return typeof detail === 'object' && detail !== null && 'code' in detail ? detail.code : undefined
}

/** Fixed text for a rule request that failed; the backend's text is not shown. The page reads the rules again after each one. */
export function ruleErrorMessage(error: unknown): string {
  const status = error instanceof ApiError ? error.status : undefined
  if (error instanceof ApiError && status === 409 && refusalCode(error) === 'rule_limit_reached') return 'Hybro holds 100 permissions at most. Delete one to add another.'
  if (status === 404 || status === 409) return RULES_CHANGED
  if (status === 503) return 'Permissions are unavailable right now. Try again.'
  return UNFINISHED
}
