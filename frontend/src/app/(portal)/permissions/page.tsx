import { Suspense } from 'react'
import type { Metadata } from 'next'
import { RulesPage } from '@/components/rules/rules-page'

export const metadata: Metadata = { title: 'Permissions – Hybro' }

export default function PermissionsPage() {
  return (
    <Suspense fallback={null}>
      <RulesPage />
    </Suspense>
  )
}
