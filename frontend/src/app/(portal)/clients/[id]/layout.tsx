import type { Metadata } from 'next'
import type { ReactNode } from 'react'

export const metadata: Metadata = { title: 'Client – Hybro' }

export default function ClientLayout({ children }: { children: ReactNode }) {
  return children
}
