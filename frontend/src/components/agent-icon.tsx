'use client'

import { useState, type ReactNode } from 'react'
import { AGENT_ICON_ATTRIBUTES, agentIconAddress, getAgentAvatarUri } from '@/lib/agent-avatar'
import { cn } from '@/lib/utils'

interface AgentIconProps {
  agentId: string
  icon: string | null | undefined
  alt?: string
  className?: string
}

/**
 * An agent's own icon, or its robot until the icon has loaded.
 *
 * Not a Radix `AvatarImage`: that one starts a request before it applies
 * `crossOrigin` and `referrerPolicy`.
 */
export function AgentIcon({ agentId, icon, alt = '', className }: AgentIconProps) {
  const address = agentIconAddress(icon)
  const imageClass = cn('size-full', className)
  // eslint-disable-next-line @next/next/no-img-element
  const robot = <img src={getAgentAvatarUri(agentId)} alt={alt} className={imageClass} />
  if (!address) return robot
  return <OwnIcon key={address} address={address} robot={robot} alt={alt} className={imageClass} />
}

function OwnIcon({ address, robot, alt, className }: { address: string; robot: ReactNode; alt: string; className: string }) {
  const [loaded, setLoaded] = useState(false)
  return (
    <>
      {loaded ? null : robot}
      {/* eslint-disable-next-line @next/next/no-img-element */}
      <img
        {...AGENT_ICON_ATTRIBUTES}
        src={address}
        alt={alt}
        className={className}
        style={loaded ? undefined : { display: 'none' }}
        onLoad={() => setLoaded(true)}
      />
    </>
  )
}
