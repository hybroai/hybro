import type { Metadata } from 'next'
import type { ReactNode } from 'react'

export const metadata: Metadata = { title: 'Chat – Hybro' }

export default function ChatLayout({ children }: { children: ReactNode }) {
  return children
}
