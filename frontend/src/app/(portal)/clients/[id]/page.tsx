'use client'

import { useParams } from 'next/navigation'
import { ClientPage } from '@/components/clients/client-page'

export default function ClientRoute() {
  const { id } = useParams<{ id: string }>()
  return <ClientPage key={id} clientId={decodeURIComponent(id)} />
}
