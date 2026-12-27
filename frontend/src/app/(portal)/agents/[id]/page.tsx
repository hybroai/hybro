'use client'

import { useParams } from 'next/navigation'
import { AgentPage } from '@/components/agents/agent-page'

export default function AgentRoute() {
  const id = decodeURIComponent(useParams<{ id: string }>().id)
  return <AgentPage key={id} agentId={id} />
}
