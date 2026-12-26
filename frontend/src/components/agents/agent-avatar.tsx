import { getAgentAvatarUri } from '@/lib/agent-avatar'
import { cn } from '@/lib/utils'

export function AgentAvatar({ agentId, large = false }: { agentId: string; large?: boolean }) {
  return (
    <span className={cn('inline-flex shrink-0 items-center justify-center bg-secondary/70', large ? 'size-[46px] rounded-[11px]' : 'size-[26px] rounded-[7px]')}>
      {/* eslint-disable-next-line @next/next/no-img-element -- a data URI */}
      <img src={getAgentAvatarUri(agentId)} alt="" className="size-[86%]" />
    </span>
  )
}
