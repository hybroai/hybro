'use client'

import Link from 'next/link'
import { useSyncExternalStore } from 'react'
import { ShieldAlert } from 'lucide-react'
import { LoadError } from '@/components/load-error'
import { NoticeBanner } from '@/components/setup/setup-banner'
import { Button } from '@/components/ui/button'
import { Skeleton } from '@/components/ui/skeleton'
import { Switch } from '@/components/ui/switch'
import { useTokenRequirement } from '@/hooks/useClients'
import { createDismissalStore } from '@/lib/dismissal'
import { routes } from '@/lib/routes'

// The Overview notice is dismissed once for good.
const noticeDismissal = createDismissalStore('hybro.token-requirement.notice-dismissed')

export const REQUIREMENT_SWITCH_ID = 'token-requirement'

/** Whether a token is required. A click asks for the other one; the page then asks the owner. */
export function RequirementSwitch({ onChange }: { onChange: (required: boolean) => void }) {
  const requirement = useTokenRequirement()
  if (!requirement.data) {
    return requirement.isError
      ? <LoadError onRetry={() => { void requirement.refetch() }}>The token requirement couldn&apos;t load.</LoadError>
      : <Skeleton className="h-[69px] max-w-[820px] rounded-xl" />
  }
  return (
    <div className="flex max-w-[820px] items-center gap-5 rounded-xl bg-card px-[18px] py-3.5 text-[13.5px]">
      <div className="min-w-0 flex-1">
        <label htmlFor={REQUIREMENT_SWITCH_ID}>Require a client token</label>
        <p id={`${REQUIREMENT_SWITCH_ID}-about`} className="text-[13px] text-muted-foreground">When this is on, Hybro refuses every program that does not send a valid token.</p>
      </div>
      <Switch id={REQUIREMENT_SWITCH_ID} aria-describedby={`${REQUIREMENT_SWITCH_ID}-about`} className="max-md:after:-inset-3.5" checked={requirement.data.required} onCheckedChange={onChange} />
    </div>
  )
}

/** Once, on the Overview, for an install that already had data and so started with the requirement off. */
export function TokenRequirementNotice() {
  const requirement = useTokenRequirement()
  const dismissed = useSyncExternalStore(noticeDismissal.subscribe, noticeDismissal.read, () => null)
  const data = requirement.data
  if (!data || data.required || !data.started_off || dismissed !== null) return null
  return (
    <NoticeBanner
      tone="warning"
      icon={ShieldAlert}
      testId="token-requirement-notice"
      title="New: client tokens"
      body='This Hybro was in use before client tokens, so it still accepts requests without one. Create a client for each app, assistant, or script on the Clients page, then turn on "Require a client token".'
      action={(
        <Button size="sm" asChild>
          <Link href={routes.clients}>Open Clients</Link>
        </Button>
      )}
      onDismiss={() => noticeDismissal.write('1')}
    />
  )
}
