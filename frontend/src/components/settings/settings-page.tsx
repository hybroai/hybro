import type { ReactNode } from 'react'
import { PageHeader } from '@/components/page-header'
import { RestartBanner } from '@/components/settings/restart-banner'

/** A Settings page: its title, the restart note, then its content. */
export function SettingsPage({ title, description, children }: { title: string; description?: string; children: ReactNode }) {
  return (
    <>
      <PageHeader title={title} description={description} />
      <RestartBanner />
      {children}
    </>
  )
}
