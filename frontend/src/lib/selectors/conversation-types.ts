import type { HitlQuestionPresentation } from '@/lib/hitl/presentation'
import type { MessageEntity, ArtifactData, ArtifactPart } from '@/stores/message-store/types'
import type { StatusView } from '@/lib/status'
import type { HITLPromptType } from '@/lib/types/sse'

// ── Agent display props ─────────────────────────────────────

export interface AgentDisplayProps extends StatusView {
  ariaLabel: string
}

// ── HITL ────────────────────────────────────────────────────

export type HitlLifecycleState =
  | 'open'
  | 'applying'
  | 'expired'
  | 'agent_timeout'
  | 'delivery_uncertain'
  | 'routing_failed'
  | 'canceled'

export interface PendingHitl {
  hitlId: string
  source: 'agent' | 'supervisor' | 'system'
  agentName: string
  question: string
  promptType: HITLPromptType
  choices?: string[]
  presentation?: HitlQuestionPresentation
  messageId: string
  interactionId: string
  interactionVersion?: number
  interactionStatus?: string
  applicationStatus?: string
  lifecycleState: HitlLifecycleState
  errorMessage?: string
  expiresAt?: string
  clientRequestId?: string
  groupId?: string
  groupTotal?: number
  groupIndex?: number
  isAnswered: boolean
  answer?: string
}

// ── Composer ────────────────────────────────────────────────

export interface ComposerState {
  mode: 'normal' | 'hitl_responding'
  isProcessing: boolean
  pendingHitls: PendingHitl[]
}

export interface AgentResponseDetail {
  messageId: string
  agentId?: string
  agentName: string
  display: AgentDisplayProps
  taskDescription: string
  content: string
  /** Ordered A2A response parts. Undefined means the legacy flattened contract. */
  parts?: ArtifactPart[]
  isStreaming: boolean
  artifacts?: ArtifactData[]
  taskStatus?: MessageEntity['taskStatus']
  taskStatusMessage?: string | null
  taskError?: string | null
  requestMessage: MessageEntity | null
  agentSource?: 'cloud' | 'local' | 'hub'
}
