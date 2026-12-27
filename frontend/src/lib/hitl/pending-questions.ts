import type { HitlPromptView } from '@/components/composer/HitlResponseBar'
import type { HitlPendingRequest } from '@/lib/api/hitl'
import { normalizePromptType } from '@/lib/hitl/hitl-message-projection'
import { parseHitlPresentation } from '@/lib/hitl/presentation'
import { hitlLifecycleState } from '@/lib/selectors/select-hitl'

/** What a chat waits for: one interaction, whose questions are answered together. */
export interface PendingQuestion {
  /** The interaction's id. */
  id: string
  /** The one a cancel must name, from 1 on; null when the row has none. */
  version: number | null
  askedAt: string | null
  hitls: HitlPromptView[]
}

/** The rows of a chat's pending questions, one entry for each interaction. */
export function pendingQuestions(rows: HitlPendingRequest[]): PendingQuestion[] {
  const questions = new Map<string, PendingQuestion>()
  for (const row of rows) {
    const id = row.interaction_id ?? row.request_id
    const question = questions.get(id) ?? { id, version: row.interaction_version || null, askedAt: row.created_at ?? null, hitls: [] }
    questions.set(id, question)
    question.hitls.push({
      hitlId: row.request_id,
      interactionId: id,
      source: row.source,
      agentName: row.agent_name,
      prompt: row.prompt,
      promptType: normalizePromptType(row.prompt_type),
      choices: row.choices ?? undefined,
      presentation: parseHitlPresentation(row),
      groupIndex: row.question_index,
      clientRequestId: row.client_request_id ?? undefined,
      lifecycleState: hitlLifecycleState({ interactionStatus: row.interaction_status, applicationStatus: row.application_status, question: row.prompt }),
      errorMessage: row.application_error ?? undefined,
    })
  }
  return [...questions.values()]
}
