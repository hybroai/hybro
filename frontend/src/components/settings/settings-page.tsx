import type { ReactNode, Ref } from 'react'
import { Loader2 } from 'lucide-react'
import { PageHeader } from '@/components/page-header'
import { RestartBanner } from '@/components/settings/restart-banner'
import { SettingsNotice } from '@/components/settings/settings-notice'
import { Button } from '@/components/ui/button'
import type { useInstanceSettings } from '@/hooks/useInstanceSettings'
import { settingsError, settingsErrorMessage } from '@/lib/api/settings'

/** A Settings page: its title, the restart note, then its content. */
export function SettingsPage({ title, description, titleRef, children }: {
  title: string
  description?: string
  titleRef?: Ref<HTMLHeadingElement>
  children: ReactNode
}) {
  return (
    <>
      <PageHeader title={title} description={description} titleRef={titleRef} />
      <RestartBanner />
      {children}
    </>
  )
}

/** Loading, refusal and failure of the settings, for the General and System pages. */
export function SettingsQueryState({ query }: { query: ReturnType<typeof useInstanceSettings> }) {
  if (query.isPending) {
    return (
      <p className="flex items-center gap-2 text-sm text-muted-foreground">
        <Loader2 className="size-4 animate-spin" aria-hidden="true" />
        Loading settings…
      </p>
    )
  }
  const failure = settingsError(query.error)
  if (failure?.status === 403) {
    return <SettingsNotice tone="neutral" title="Only an admin can view and change these settings." />
  }
  return (
    <SettingsNotice
      tone="error"
      role="alert"
      title="Settings could not be loaded"
      action={<Button variant="secondary" size="console" onClick={() => void query.refetch()}>Try again</Button>}
    >
      {settingsErrorMessage(query.error)}
    </SettingsNotice>
  )
}
