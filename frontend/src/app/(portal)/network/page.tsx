import { redirect } from 'next/navigation'
import { routes } from '@/lib/routes'

// Deprecated redirect; it will be removed in a later release.
export default async function NetworkPage({ searchParams }: { searchParams: Promise<{ select?: string | string[] }> }) {
  const { select } = await searchParams
  const [, kind, id] = (typeof select === 'string' && /^(subnet|agent):(.+)$/.exec(select)) || []
  redirect(kind ? (kind === 'subnet' ? routes.group : routes.agent)(id) : routes.groupsMap)
}
