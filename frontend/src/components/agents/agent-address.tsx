'use client'

import { useEffect, useRef, useState } from 'react'
import { Eye, EyeOff } from 'lucide-react'
import { CopyButton } from '@/components/copy-button'
import { Button } from '@/components/ui/button'
import { getAgentAddress } from '@/lib/api/agent'

/**
 * The address of an agent, hidden. It can hold a secret, so it is read only when
 * asked for, stays only here, and is gone when it is hidden again.
 */
export function AgentAddress({ agentId }: { agentId: string }) {
  return <Address key={agentId} agentId={agentId} />
}

function Address({ agentId }: { agentId: string }) {
  const [address, setAddress] = useState<string | null>(null)
  const [failed, setFailed] = useState(false)
  const reading = useRef<AbortController | null>(null)
  useEffect(() => () => reading.current?.abort(), [])

  const flip = async () => {
    reading.current?.abort()
    setFailed(false)
    if (address !== null) return setAddress(null)
    const { signal } = reading.current = new AbortController()
    try {
      const answer = await getAgentAddress(agentId, signal)
      if (!signal.aborted) setAddress(answer.address)
    } catch {
      if (!signal.aborted) setFailed(true)
    }
  }

  const shown = address !== null
  const Icon = shown ? EyeOff : Eye
  return (
    <span className="flex min-w-0 flex-wrap items-center gap-x-1">
      <span className="min-w-0 font-mono text-xs leading-[inherit] wrap-anywhere">
        {shown ? address : <span role="img" aria-label="Hidden">{'•'.repeat(16)}</span>}
      </span>
      <Button variant="ghost" size="iconSm" aria-label={shown ? 'Hide address' : 'Show address'} className="-my-1 size-[26px] max-md:size-9" onClick={() => { void flip() }}>
        <Icon className="size-3.5" aria-hidden="true" />
      </Button>
      <CopyButton value={async () => (await getAgentAddress(agentId)).address} label="Copy address" />
      {failed ? <span role="alert" className="basis-full text-[13px] text-status-error">The address couldn&apos;t load. Try again.</span> : null}
    </span>
  )
}
