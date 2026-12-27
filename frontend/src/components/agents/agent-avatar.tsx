'use client'

import { useState } from 'react'
import { AGENT_ICON_ATTRIBUTES, agentIconAddress, getAgentAvatarUri } from '@/lib/agent-avatar'
import { isSystemAgent } from '@/lib/system-agents'
import { cn } from '@/lib/utils'

const SIZES = {
  small: 'size-5 rounded-[5px]',
  default: 'size-[26px] rounded-[7px] bg-secondary/70',
  medium: 'size-[34px] rounded-lg bg-secondary/70',
  large: 'size-[46px] rounded-[11px] bg-secondary/70',
}

/** The icons that loaded before; drawn again, they show at once. */
const loadedIcons = new Set<string>()

/**
 * The picture of an agent: its own icon, or its robot until that has loaded.
 * The name stands beside it. `icon` is what the agent's card says; a place that
 * does not know the agent gives `undefined`.
 */
export function AgentAvatar({ agentId, icon, size = 'default' }: { agentId: string; icon: string | null | undefined; size?: keyof typeof SIZES }) {
  const address = isSystemAgent(agentId) ? undefined : agentIconAddress(icon)
  return (
    <span className={cn('inline-flex shrink-0 items-center justify-center overflow-hidden', SIZES[size])}>
      {address
        // A new address starts from the robot again.
        ? <OwnIcon key={address} address={address} agentId={agentId} small={size === 'small'} />
        : <Robot agentId={agentId} small={size === 'small'} />}
    </span>
  )
}

function Robot({ agentId, small }: { agentId: string; small: boolean }) {
  // eslint-disable-next-line @next/next/no-img-element -- a data URI
  return <img src={getAgentAvatarUri(agentId)} alt="" className={small ? 'size-full' : 'size-[86%]'} />
}

/** Not a Radix `AvatarImage`: that one starts a request before it applies `crossOrigin` and `referrerPolicy`. */
function OwnIcon({ address, agentId, small }: { address: string; agentId: string; small: boolean }) {
  const [loaded, setLoaded] = useState(() => loadedIcons.has(address))
  return (
    <>
      {loaded ? null : <Robot agentId={agentId} small={small} />}
      {/* eslint-disable-next-line @next/next/no-img-element -- its host is not known */}
      <img
        {...AGENT_ICON_ATTRIBUTES}
        src={address}
        alt=""
        className="size-full object-contain"
        style={loaded ? undefined : { display: 'none' }}
        onLoad={() => {
          loadedIcons.add(address)
          setLoaded(true)
        }}
        onError={() => {
          loadedIcons.delete(address)
          setLoaded(false)
        }}
      />
    </>
  )
}
