import { Suspense } from 'react'
import type { Metadata } from 'next'
import { RulesPage } from '@/components/rules/rules-page'

export const metadata: Metadata = { title: 'Rules – Hybro' }

export default function RulesRoute() {
  return (
    <Suspense fallback={null}>
      <RulesPage />
    </Suspense>
  )
}
