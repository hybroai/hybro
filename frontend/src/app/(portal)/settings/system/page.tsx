import type { Metadata } from 'next'
import { SettingsPage } from '@/components/settings/settings-page'
import { SystemSection } from '@/components/settings/system-section'

export const metadata: Metadata = { title: 'System · Settings – Hybro' }

export default function SystemSettingsPage() {
  return (
    <SettingsPage title="System">
      <SystemSection />
    </SettingsPage>
  )
}
