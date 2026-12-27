'use client'

import { useParams, useSearchParams } from 'next/navigation'
import { SessionPage } from '@/components/sessions/session-page'

export default function SessionRoute() {
  const params = useParams<{ id: string }>()
  const message = useSearchParams().get('message')
  // A link to another message opens the page anew.
  return <SessionPage key={`${params.id}?${message}`} sessionId={params.id} message={message} />
}
