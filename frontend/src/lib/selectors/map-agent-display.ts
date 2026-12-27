import type { MessageEntity } from '@/stores/message-store/types'
import type { AgentDisplayProps } from './conversation-types'
import type { StatusTone } from '@/lib/status'
import type { TaskState } from '@/lib/types/sse'

function make(name: string, label: string, tone: StatusTone): AgentDisplayProps {
  return { label, tone, ariaLabel: `${name} — ${label}` }
}

export function mapAgentDisplayProps(entity: MessageEntity): AgentDisplayProps {
  const name = entity.senderName ?? 'Agent'
  const status: TaskState | null | undefined = entity.taskStatus

  if (status == null) return make(name, 'Working', 'running')

  switch (status) {
    case 'submitted':
      return make(name, 'Working', 'running')

    case 'working': {
      const hasContent = (entity.content ?? '').trim().length > 0
      return hasContent
        ? make(name, 'Streaming', 'running')
        : make(name, 'Working', 'running')
    }

    case 'completed':
      return make(name, 'Completed', 'done')

    case 'failed':
      return make(name, 'Failed', 'failed')

    case 'rejected':
      return make(name, 'Rejected', 'failed')

    case 'canceled':
      return make(name, 'Canceled', 'stopped')

    case 'input-required':
      if (!entity.hitlRequestId) return make(name, 'Working', 'running')
      return make(name, 'Needs Input', 'question')

    case 'auth-required':
      if (!entity.hitlRequestId) return make(name, 'Working', 'running')
      return make(name, 'Auth Required', 'question')

    case 'policy-required':
      if (!entity.hitlRequestId) return make(name, 'Working', 'running')
      return make(name, 'Policy Required', 'waiting')

    case 'expired':
      return make(name, 'Expired', 'stopped')

    case 'unknown':
      return make(name, 'Working', 'running')

    default: {
      const _exhaustive: never = status
      return _exhaustive
    }
  }
}
