import type { Metadata } from 'next'
import { ClientsPage } from '@/components/clients/clients-page'

export const metadata: Metadata = { title: 'Clients – Hybro' }

export default function ClientsRoute() {
  return <ClientsPage />
}
