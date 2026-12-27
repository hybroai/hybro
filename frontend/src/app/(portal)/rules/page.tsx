import { redirect } from 'next/navigation'
import { routes } from '@/lib/routes'

// Deprecated redirect; it will be removed in a later release.
export default async function LegacyRulesPage({ searchParams }: { searchParams: Promise<Record<string, string | string[] | undefined>> }) {
  const query = new URLSearchParams(Object.entries(await searchParams).flatMap(([name, value]) => [value ?? []].flat().map(item => [name, item])))
  redirect(query.size ? `${routes.rules}?${query}` : routes.rules)
}
