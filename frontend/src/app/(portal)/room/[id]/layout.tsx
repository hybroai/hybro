import type { Metadata } from 'next'
import type { ReactNode } from 'react'

export const metadata: Metadata = { title: 'Chat – Hybro' }

export default function RoomLayout({ children }: { children: ReactNode }) {
  return children
}
