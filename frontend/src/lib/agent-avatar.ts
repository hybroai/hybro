import { createAvatar } from '@dicebear/core'
import { bottts } from '@dicebear/collection'
import { isSystemAgent } from './system-agents'

const cache = new Map<string, string>()

export function getAgentAvatarUri(seed: string): string {
  if (isSystemAgent(seed)) {
    return '/favicon.svg'
  }

  const cached = cache.get(seed)
  if (cached) return cached

  const uri = createAvatar(bottts, {
    seed,
    size: 128,
    radius: 10,
    randomizeIds: true,
  }).toDataUri()

  cache.set(seed, uri)
  return uri
}

/** An agent's icon comes from another server, so it loads without credentials and without a referrer. */
export const AGENT_ICON_ATTRIBUTES = { crossOrigin: 'anonymous', referrerPolicy: 'no-referrer' } as const

/** The address of an agent's own icon if it is a whole web address or an image as data; else the robot is shown. */
export function agentIconAddress(icon: string | null | undefined): string | undefined {
  return icon && /^(https?:\/\/|data:image\/)/i.test(icon) ? icon : undefined
}
