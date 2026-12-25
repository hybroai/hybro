import type { MessageEntity } from '@/stores/message-store/types'
import type { AgentDisplayProps } from './conversation-types'
import type { TaskState } from '@/lib/types/sse'

function make(name: string, label: string, tone: AgentDisplayProps['tone'], isAnimated: boolean): AgentDisplayProps {
  return { label, tone, isAnimated, ariaLabel: `${name} — ${label}` }
}

export function mapAgentDisplayProps(entity: MessageEntity): AgentDisplayProps {
  const name = entity.senderName ?? 'Agent'
  const status: TaskState | null | undefined = entity.taskStatus

  if (status == null) return make(name, 'Working', 'accent', true)

  switch (status) {
    case 'submitted':
      return make(name, 'Working', 'accent', true)

    case 'working': {
      const hasContent = (entity.content ?? '').trim().length > 0
      return hasContent
        ? make(name, 'Streaming', 'accent', true)
        : make(name, 'Working', 'accent', true)
    }

    case 'completed':
      return make(name, 'Completed', 'muted', false)

    case 'failed':
      return make(name, 'Failed', 'danger', false)

    case 'rejected':
      return make(name, 'Rejected', 'danger', false)

    case 'canceled':
      return make(name, 'Canceled', 'neutral', false)

    case 'input-required':
      if (!entity.hitlRequestId) return make(name, 'Working', 'accent', true)
      return make(name, 'Needs Input', 'warning', true)

    case 'auth-required':
      if (!entity.hitlRequestId) return make(name, 'Working', 'accent', true)
      return make(name, 'Auth Required', 'warning', false)

    case 'policy-required':
      if (!entity.hitlRequestId) return make(name, 'Working', 'accent', true)
      return make(name, 'Policy Required', 'warning', false)

    case 'expired':
      return make(name, 'Expired', 'muted', false)

    case 'unknown':
      return make(name, 'Working', 'accent', true)

    default: {
      const _exhaustive: never = status
      return _exhaustive
    }
  }
}
