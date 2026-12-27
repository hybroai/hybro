import { Suspense } from 'react'
import type { Metadata } from 'next'
import { ConnectPage } from '@/components/connect/connect-page'

export const metadata: Metadata = { title: 'Connect – Hybro' }

export default function ConnectRoute() {
  return <Suspense fallback={null}><ConnectPage /></Suspense>
}
