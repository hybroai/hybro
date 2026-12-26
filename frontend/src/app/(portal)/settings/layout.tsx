import type React from 'react'
import { RestartBanner } from '@/components/settings/restart-banner'
import { SettingsPanes } from '@/components/settings/settings-panes'

export default function SettingsLayout({ children }: { children: React.ReactNode }) {
  return (
    <div className="page-container">
      <div className="page-content flex flex-col gap-6">
        {children}
        <RestartBanner />
        <SettingsPanes />
      </div>
    </div>
  )
}
