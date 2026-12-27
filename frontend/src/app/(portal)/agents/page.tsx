import { Suspense } from 'react'
import type { Metadata } from 'next'
import { AgentsPage } from '@/components/agents/agents-page'

export const metadata: Metadata = { title: 'Agents – Hybro' }

export default function AgentsRoute() {
  return (
    <Suspense fallback={null}>
      <AgentsPage />
    </Suspense>
  )
}
