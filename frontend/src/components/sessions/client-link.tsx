import Link from 'next/link'
import type { SessionClient } from '@/lib/api/session'
import { routes } from '@/lib/routes'
import { NO_TOKEN_CLIENT_ID } from '@/lib/session-conversation'
import { sessionClientName } from '@/lib/session-format'

/** The client of a session, with a link to its page. "No token" is not a client and has none. */
export function ClientLink({ session }: { session: { client: SessionClient } }) {
  const name = sessionClientName(session)
  const { client_id: id } = session.client
  if (id === NO_TOKEN_CLIENT_ID) return name
  return <Link href={routes.client(id)} className="text-link underline-offset-[3px] hover:underline">{name}</Link>
}
