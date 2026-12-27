import { redirect } from 'next/navigation'
import { routes } from '@/lib/routes'

// Deprecated redirect; it will be removed in a later release.
export default async function LegacyManageAgentPage({ params }: { params: Promise<{ id: string }> }) {
  const { id } = await params
  redirect(routes.agent(decodeURIComponent(id)))
}
