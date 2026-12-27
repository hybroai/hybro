import { Suspense } from 'react'
import type { Metadata } from 'next'
import { SessionsPage } from '@/components/sessions/sessions-page'

export const metadata: Metadata = { title: 'Sessions – Hybro' }

export default function SessionsRoute() {
  return (
    <Suspense fallback={null}>
      <SessionsPage />
    </Suspense>
  )
}
