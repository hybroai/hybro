'use client'

import { useParams } from 'next/navigation'
import { GroupPage } from '@/components/groups/group-page'

export default function GroupRoute() {
  const { id } = useParams<{ id: string }>()
  return <GroupPage key={id} groupId={decodeURIComponent(id)} />
}
