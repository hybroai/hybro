import Link from 'next/link'
import { StatusIndicator } from '@/components/status-indicator'
import { Skeleton } from '@/components/ui/skeleton'
import type { SessionList } from '@/hooks/useSessions'
import { routes } from '@/lib/routes'
import { applySessionListState, DEFAULT_SESSION_LIST_STATE, sessionName, sessionStatusOf } from '@/lib/session-list-state'
import { SESSION_STATUS } from '@/lib/status'

/** The last four sessions of a list, for a side pane; nothing when there is none. */
export function RecentSessions({ list }: { list: SessionList }) {
  if (list.isPending) return <Skeleton role="status" aria-label="Loading sessions" className="h-24 shrink-0" />
  if (!list.data) return <p role="alert" className="text-status-error">Sessions couldn&apos;t load.</p>
  const recent = applySessionListState(list.sessions, DEFAULT_SESSION_LIST_STATE).slice(0, 4)
  if (!recent.length) return null
  return (
    <section aria-label="Recent sessions">
      <h3 className="mb-2.5 text-xs text-muted-foreground">Recent sessions</h3>
      <ul className="divide-y">
        {recent.map(session => (
          <li key={session.session_id}>
            <Link href={routes.session(session.session_id)} className="group flex min-h-[46px] items-center gap-[11px] py-[7px] text-[13.5px]">
              <span className="min-w-0 flex-1 truncate underline-offset-[3px] group-hover:underline">{sessionName(session)}</span>
              <StatusIndicator view={SESSION_STATUS[sessionStatusOf(session)]} className="shrink-0 gap-[7px] text-[13px]" />
            </Link>
          </li>
        ))}
      </ul>
    </section>
  )
}
