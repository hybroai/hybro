import {
  Circle, CircleCheck, CircleMinus, CircleSlash, CircleX, Clock, LoaderCircle, MessageCircleQuestionMark, type LucideIcon,
} from 'lucide-react'
import type { McpStatus } from '@/lib/mcp'
import type { RoomHistoryStatus } from '@/lib/api/room'
import type { SessionState } from '@/lib/api/session'
import type { NetworkAgent } from '@/components/networks/types'
import type { AgentInactiveReason } from '@/lib/types/agent'

/** How each kind of state looks, everywhere: one icon and one color for the icon and its label. */
export const STATUS_LOOK = {
  done: { icon: CircleCheck, text: 'text-status-online' },
  running: { icon: LoaderCircle, text: 'text-status-running' },
  waiting: { icon: Clock, text: 'text-status-warning' },
  question: { icon: MessageCircleQuestionMark, text: 'text-status-warning' },
  client: { icon: MessageCircleQuestionMark, text: 'text-status-client' },
  failed: { icon: CircleX, text: 'text-status-error' },
  stopped: { icon: CircleSlash, text: 'text-status-offline' },
  offline: { icon: CircleMinus, text: 'text-status-offline' },
  idle: { icon: Circle, text: 'text-status-offline' },
} satisfies Record<string, { icon: LucideIcon; text: string }>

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

export function sessionStateView(state: SessionState): StatusView {
  switch (state) {
    case 'waiting_on_owner': return view('Needs you', 'waiting')
    case 'waiting_on_client': return view('With client', 'client')
    case 'working': return view('Working', 'running')
    case 'open': return view('Open', 'idle')
    case 'completed': return view('Completed', 'done')
    case 'rejected': return view('Rejected', 'stopped')
    case 'denied': return view('Denied', 'stopped')
    case 'failed': return view('Failed', 'failed')
    case 'closed': return view('Closed', 'stopped')
  }
}
