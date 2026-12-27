import type { ReactNode } from 'react'
import Link from 'next/link'
import { CopyButton } from '@/components/copy-button'
import { DetailList } from '@/components/detail-list'
import { routes } from '@/lib/routes'
import { inactiveReasonText } from '@/lib/status'
import type { Agent } from '@/lib/types/agent'
import { AgentAddress } from './agent-address'

const SETTINGS = 'Settings, Model provider'

/** Why it waits for setup, with a link to where that is done. */
export function SetupNote({ agent }: { agent: Agent }) {
  const text = agent.status === 'active' ? null : inactiveReasonText(agent.inactive_reason)
  if (!text) return null
  const [before, after] = text.split(SETTINGS)
  return (
    <p className="text-[13px] text-muted-foreground">
      {before}<Link href={routes.settingsModelProvider} className="text-link underline-offset-[3px] hover:underline">{SETTINGS}</Link>{after}
    </p>
  )
}

export function TechnicalDetails({ agent: { agent_id: id, version }, className }: { agent: Agent; className: string }) {
  const rows: [string, ReactNode][] = [
    ['Address', <AgentAddress key="address" agentId={id} />],
    ['Agent ID', (
      <span key="id" className="flex min-w-0 items-center gap-1">
        <span className="min-w-0 font-mono text-xs leading-[inherit] wrap-anywhere">{id}</span>
        <CopyButton value={id} label="Copy agent ID" />
      </span>
    )],
  ]
  return <DetailList className={className} rows={version ? [['Version', version], ...rows] : rows} />
}
