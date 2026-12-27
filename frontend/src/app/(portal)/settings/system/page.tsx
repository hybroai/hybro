import { Suspense } from 'react'
import type { Metadata } from 'next'
import { SystemPage } from '@/components/settings/system-page'

export const metadata: Metadata = { title: 'System · Settings – Hybro' }

export default function SystemSettingsPage() {
  return (
    <Suspense fallback={null}>
      <SystemPage />
    </Suspense>
  )
}
