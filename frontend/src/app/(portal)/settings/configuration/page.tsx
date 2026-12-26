import type { Metadata } from 'next'
import { ConfigurationSection } from '@/components/settings/configuration-section'
import { SettingsPage } from '@/components/settings/settings-page'

export const metadata: Metadata = { title: 'Configuration · Settings – Hybro' }

export default function ConfigurationSettingsPage() {
  return (
    <SettingsPage title="Configuration" description="How Hybro runs on this machine.">
      <ConfigurationSection />
    </SettingsPage>
  )
}
