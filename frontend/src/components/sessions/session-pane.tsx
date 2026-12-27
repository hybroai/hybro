'use client'

import { ChevronRight } from 'lucide-react'
import { CopyButton } from '@/components/copy-button'
import { DetailList } from '@/components/detail-list'
import { StatusIndicator } from '@/components/status-indicator'
import { Collapsible, CollapsibleContent, CollapsibleTrigger } from '@/components/ui/collapsible'
import { Skeleton } from '@/components/ui/skeleton'
import { useSessionConversation } from '@/hooks/useSessionConversation'
import { ApiError } from '@/lib/api-client'
import { formatAgo } from '@/lib/session-format'
import { SESSION_STATUS, sessionStatus } from '@/lib/status'
import { ClientLink } from './client-link'
import { Conversation } from './conversation'

const DETAILS = 'grid-cols-[128px_minmax(0,1fr)] max-md:grid-cols-[112px_minmax(0,1fr)]'

/** A session in the side pane: its newest messages, also to answer. Mount it new for each session. */
export function SessionPane({ sessionId }: { sessionId: string }) {
  const { record, steps, sessionSteps, state, canLoadEarlier, refresh } = useSessionConversation(sessionId)
  if (record.isLoading) return <Skeleton className="h-24 shrink-0" role="status" aria-label="Loading session" />
  if (record.error instanceof ApiError && record.error.status === 404) {
    return <p className="text-muted-foreground">This session was not found.</p>
  }
  if (!record.data) return <p className="text-status-error">The session couldn&apos;t load. It refreshes automatically.</p>

  const { client, reason, last_activity_at: lastActivity, closed_at: closedAt } = record.data
  const now = Math.max(record.dataUpdatedAt, steps.dataUpdatedAt)
  const total = steps.data?.total_steps ?? 0
  return (
    <>
      <StatusIndicator view={SESSION_STATUS[sessionStatus({ state: state ?? record.data.state, reason, clientId: client.client_id })]} className="gap-[7px] text-[13px]" />
      <DetailList
        className={DETAILS}
        rows={[
          ['Client', <ClientLink key="client" session={record.data} />],
          ['Last activity', <time key="activity" dateTime={lastActivity}>{formatAgo(lastActivity, now)}</time>],
        ]}
      />
      <section aria-label="Conversation" className="flex flex-col gap-[18px]">
        {canLoadEarlier ? <p className="text-[13px] text-muted-foreground">Older messages are on the session&apos;s page.</p> : null}
        {steps.isLoading ? <Skeleton className="h-24" /> : null}
        {steps.isError && !steps.data ? <p className="text-status-error">The record couldn&apos;t load. It refreshes automatically.</p> : null}
        {steps.data && !total ? <p className="text-muted-foreground">No messages yet.</p> : null}
        <Conversation
          short
          messages={sessionSteps.map((step, index) => ({ step, number: total - sessionSteps.length + index + 1, only: null }))}
          sessionId={sessionId}
          client={client}
          today={new Date(now).toDateString()}
          refresh={refresh}
          closedAt={closedAt}
        />
      </section>
      <Collapsible>
        <CollapsibleTrigger className="group flex cursor-pointer items-center gap-[7px] text-[13px] text-muted-foreground hover:text-foreground max-md:min-h-11">
          <ChevronRight aria-hidden="true" className="size-3.5 group-data-[state=open]:rotate-90" />Technical details
        </CollapsibleTrigger>
        <CollapsibleContent className="pt-3 pl-[21px]">
          <DetailList className={DETAILS} rows={[['Session ID', (
            <span key="id" className="flex min-w-0 items-center gap-1">
              <span className="min-w-0 font-mono text-xs leading-[inherit] wrap-anywhere">{sessionId}</span>
              <CopyButton value={sessionId} label="Copy session ID" />
            </span>
          )]]} />
        </CollapsibleContent>
      </Collapsible>
    </>
  )
}
