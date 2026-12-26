import {
  Circle, CircleCheck, CircleMinus, CircleSlash, CircleX, Clock, LoaderCircle, MessageCircleQuestionMark, type LucideIcon,
} from 'lucide-react'
import type { McpStatus } from '@/lib/mcp'
import type { RoomHistoryStatus } from '@/lib/api/room'
import type { ClientView } from '@/lib/api/clients'
import type { SessionState } from '@/lib/api/session'
import type { NetworkAgent } from '@/components/networks/types'
import { HYBRO_CHAT_CLIENT_ID, isCanceled } from '@/lib/session-format'
import type { AgentInactiveReason } from '@/lib/types/agent'

/** A message in the row of dots: a ring waits, an arc runs, a cross failed. */
export type DotShape = 'ring' | 'arc' | 'cross' | 'dot'

/** How each kind of state looks, everywhere: one icon, one color for the icon and its label, and the shape of its dot. */
export const STATUS_LOOK = {
  done: { icon: CircleCheck, text: 'text-status-online', shape: 'dot' },
  running: { icon: LoaderCircle, text: 'text-status-running', shape: 'arc' },
  waiting: { icon: Clock, text: 'text-status-warning', shape: 'ring' },
  question: { icon: MessageCircleQuestionMark, text: 'text-status-warning', shape: 'ring' },
  client: { icon: MessageCircleQuestionMark, text: 'text-status-client', shape: 'ring' },
  failed: { icon: CircleX, text: 'text-status-error', shape: 'cross' },
  stopped: { icon: CircleSlash, text: 'text-status-offline', shape: 'dot' },
  offline: { icon: CircleMinus, text: 'text-status-offline', shape: 'dot' },
  idle: { icon: Circle, text: 'text-status-offline', shape: 'dot' },
} satisfies Record<string, { icon: LucideIcon; text: string; shape: DotShape }>

export type StatusTone = keyof typeof STATUS_LOOK

export interface StatusView {
  label: string
  tone: StatusTone
}

const view = (label: string, tone: StatusTone): StatusView => ({ label, tone })

const INACTIVE_REASONS: Record<AgentInactiveReason, { label: string; text: string }> = {
  provider_not_configured: {
    label: 'Needs model provider',
    text: 'Needs a model provider. Set one up in Settings, Model provider.',
  },
  image_model_not_configured: {
    label: 'Needs image model',
    text: 'Needs an image model. Choose one in Settings, Model provider.',
  },
}

/** Why an agent waits for setup, in words; null when it does not. */
export function inactiveReasonText(reason: AgentInactiveReason | null | undefined): string | null {
  return reason ? INACTIVE_REASONS[reason].text : null
}

export function agentStatusView(status: NetworkAgent['status'], inactiveReason?: AgentInactiveReason | null): StatusView {
  if (status === 'inactive' && inactiveReason) return view(INACTIVE_REASONS[inactiveReason].label, 'waiting')
  switch (status) {
    case 'active': return view('Online', 'done')
    case 'inactive':
    case 'unavailable': return view('Offline', 'offline')
    case 'deleted': return view('Removed', 'failed')
    default: return view('Unverified', 'idle')
  }
}

export function agentStatusRank(status: NetworkAgent['status']): number {
  return { active: 0, unknown: 1, inactive: 2, unavailable: 2, deleted: 3 }[status]
}

export function gatewayStatusView(status: McpStatus | 'checking' | 'error'): StatusView {
  switch (status) {
    case 'ready': return view('Ready', 'done')
    case 'checking': return view('Checking', 'running')
    case 'error': return view("Can't check", 'failed')
    default: return view('Unavailable', 'offline')
  }
}

export function roomStatusView(status: RoomHistoryStatus): StatusView | null {
  switch (status) {
    case 'queued': return view('Queued', 'idle')
    case 'processing': return view('Running', 'running')
    case 'awaiting_input': return view('Needs input', 'question')
    default: return null
  }
}

export const CLIENT_STATUS = {
  active: view('Active', 'done'),
  unused: view('Not connected yet', 'offline'),
  revoked: view('Revoked', 'stopped'),
} satisfies Record<string, StatusView>

export type ClientStatus = keyof typeof CLIENT_STATUS

export function clientStatus(client: ClientView): ClientStatus {
  if (!client.has_token) return 'revoked'
  return client.last_used_at || client.managed ? 'active' : 'unused'
}

/** What a session or a message shows, in the order of who has to act. */
export const SESSION_STATUS = {
  waiting_on_owner: view('Needs approval', 'waiting'),
  needs_answer: view('Needs your answer', 'question'),
  failed: view('Failed', 'failed'),
  working: view('Running', 'running'),
  waiting_on_client: view('Waiting on client', 'client'),
  completed: view('Completed', 'done'),
  denied: view('Denied by a rule', 'stopped'),
  rejected: view('Refused by you', 'stopped'),
  canceled: view('Canceled', 'stopped'),
  closed: view('Closed', 'stopped'),
  open: view('Open', 'idle'),
} satisfies Record<string, StatusView>

export type SessionStatus = keyof typeof SESSION_STATUS

interface StatusSource {
  state: SessionState
  reason: string | null
  clientId: string | null
}

export function sessionStatus({ state, reason, clientId }: StatusSource): SessionStatus {
  if (state === 'waiting_on_client' && clientId === HYBRO_CHAT_CLIENT_ID) return 'needs_answer'
  if (state === 'failed' && isCanceled(reason)) return 'canceled'
  return state
}

/** A message that is `closed` was stopped by the close of its session. */
export function messageStatus(message: StatusSource): SessionStatus {
  return message.state === 'closed' ? 'canceled' : sessionStatus(message)
}
