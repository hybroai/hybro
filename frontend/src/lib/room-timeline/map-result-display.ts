import type { AgentDisplayProps } from '@/lib/selectors/conversation-types'
import type { StatusTone } from '@/lib/status'
import { OWNER_WAIT_LABEL } from '@/lib/turn-lifecycle/owner-wait'
import type { AgentResultViewModel } from './types'

function make(name: string, label: string, tone: StatusTone): AgentDisplayProps {
  return { label, tone, ariaLabel: `${name} — ${label}` }
}

export function mapResultDisplayProps(
  result: AgentResultViewModel,
  isStreaming: boolean,
  displayContent?: string,
): AgentDisplayProps {
  const name = result.agentName
  const visibleContent = (displayContent ?? result.content).trim()

  switch (result.status) {
    case 'working':
      if (result.isSummaryAgent) {
        return make(name, 'Synthesizing', 'running')
      }
      return isStreaming && visibleContent.length > 0
        ? make(name, 'Streaming', 'running')
        : make(name, 'Working', 'running')
    case 'completed':
      return make(name, 'Completed', 'done')
    case 'failed':
      return make(name, 'Failed', 'failed')
    case 'canceled':
      return make(name, 'Canceled', 'stopped')
    case 'awaiting_input':
      return result.awaitsOwner
        ? make(name, OWNER_WAIT_LABEL, 'waiting')
        : make(name, 'Needs Input', 'question')
  }
}
