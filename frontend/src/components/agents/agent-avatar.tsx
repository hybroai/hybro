import { getAgentAvatarUri } from '@/lib/agent-avatar'
import { cn } from '@/lib/utils'

const SIZES = { small: 'size-5 rounded-[5px]', default: 'size-[26px] rounded-[7px]', large: 'size-[46px] rounded-[11px]' }

export function AgentAvatar({ agentId, size = 'default' }: { agentId: string; size?: keyof typeof SIZES }) {
  return (
    <span className={cn('inline-flex shrink-0 items-center justify-center bg-secondary/70', SIZES[size])}>
      {/* eslint-disable-next-line @next/next/no-img-element -- a data URI */}
      <img src={getAgentAvatarUri(agentId)} alt="" className="size-[86%]" />
    </span>
  )
}
