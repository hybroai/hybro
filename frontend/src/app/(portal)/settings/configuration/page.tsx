import type { Metadata } from 'next'
import { GeneralPage } from '@/components/settings/general-page'

export const metadata: Metadata = { title: 'General · Settings – Hybro' }

export default function GeneralSettingsPage() {
  return <GeneralPage />
}
