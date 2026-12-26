import type React from 'react'
import type { Metadata } from 'next'
import '@/app/globals.css'
import { PortalFrame } from '@/components/portal/portal-frame'
import { SettingsDialogProvider } from '@/components/settings/settings-dialog-provider'
import { AuthGate, AuthProvider } from '@/lib/auth'

export const metadata: Metadata = {
  title: 'HYBRO AI – Your Local & Remote Hybrid Agent Platform',
  description:
    'Work with local and remote AI agents in a unified, private platform. Connect on-device or cloud-based agents and get things done.',
}

export default function PortalLayout({
  children,
}: {
  children: React.ReactNode
}) {
  return (
    // The one gate: every portal page needs the owner's sign-in.
    <AuthProvider>
      <AuthGate>
        <SettingsDialogProvider>
          <link rel="icon" href="/favicon.svg" type="image/svg+xml" />
          <PortalFrame>{children}</PortalFrame>
        </SettingsDialogProvider>
      </AuthGate>
    </AuthProvider>
  )
}
