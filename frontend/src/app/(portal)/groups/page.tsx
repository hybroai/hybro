import type { Metadata } from 'next'
import { GroupsPage } from '@/components/groups/groups-page'

export const metadata: Metadata = { title: 'Groups – Hybro' }

export default function GroupsRoute() {
  return <GroupsPage />
}
