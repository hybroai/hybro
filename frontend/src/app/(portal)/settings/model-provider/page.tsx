import type { Metadata } from 'next'
import { ModelProviderSection } from '@/components/settings/model-provider-section'
import { SettingsPage } from '@/components/settings/settings-page'

export const metadata: Metadata = { title: 'Model provider · Settings – Hybro' }

export default function ModelProviderSettingsPage() {
  return (
    <SettingsPage title="Model provider" description="The service behind Chat and the agents that come with Hybro.">
      <ModelProviderSection />
    </SettingsPage>
  )
}
