import type { Metadata } from 'next'
import { PageHeader } from '@/components/page-header'

export const metadata: Metadata = { title: 'Model provider · Settings – Hybro' }

// The section renders in the Settings layout (SettingsPanes), so it stays mounted across pages.
// The title is here because Next.js scrolls to the top only for a page that draws something.
export default function ModelProviderSettingsPage() {
  return <PageHeader title="Settings" />
}
