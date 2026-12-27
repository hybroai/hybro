'use client'

import { useEffect, useRef, type ReactNode } from 'react'
import { RefreshCw } from 'lucide-react'
import { toast } from 'sonner'
import { Button } from '@/components/ui/button'
import { isRestarting, useInstanceSettings, useRestartServices, useRestartStarting } from '@/hooks/useInstanceSettings'
import type { SettingsField } from '@/lib/api/settings'
import { publicConfig } from '@/lib/config'
import type { PublicConfig } from '@/lib/config-schema'
import { cn } from '@/lib/utils'

const names = (fields: SettingsField[]) => fields.map(field => field.label).join(', ')

/** A browser reads these once per page load, so a page can still hold the value from before a restart. */
function isStale({ key, value, restart_pending: waits }: SettingsField): boolean {
  const [section, name] = key.split('.')
  return section === 'frontend' && !waits && publicConfig()[name as keyof PublicConfig] !== value
}

function Note({ tone, role = 'status', action, children }: {
  tone: 'waiting' | 'running' | 'failed'
  role?: 'status' | 'alert'
  action?: ReactNode
  children: ReactNode
}) {
  return (
    <div
      role={role}
      className={cn(
        'flex max-w-[880px] flex-wrap items-center gap-3 rounded-[10px] py-2.5 pr-2.5 pl-4 text-[13.5px]',
        tone === 'waiting' && 'bg-status-warning-soft text-status-warning',
        tone === 'running' && 'bg-status-running-soft text-status-running',
        tone === 'failed' && 'bg-status-error/10 text-status-error',
      )}
    >
      <RefreshCw aria-hidden="true" className={cn('size-4 shrink-0', tone === 'running' && 'motion-safe:animate-spin')} />
      <span className="min-w-0 flex-[1_1_200px]">{children}</span>
      {action}
    </div>
  )
}

/** The restart note of every Settings page: saved settings that wait, a running restart, and one that failed. */
export function RestartBanner() {
  const { data: view } = useInstanceSettings()
  const restart = useRestartServices()
  const starting = useRestartStarting()
  const running = isRestarting(view)
  const state = view?.restart.state

  // Only a restart that this page saw is announced.
  const sawRestart = useRef(false)
  useEffect(() => {
    if (running) sawRestart.current = true
    else if (sawRestart.current) {
      sawRestart.current = false
      if (state === 'completed') toast.success('Hybro restarted.')
    }
  }, [running, state])

  if (!view) return null
  if (running || starting) return <Note tone="running">Restarting Hybro. This page connects again by itself.</Note>

  const restartNow = view.restart.available && view.restart_pending
    ? <Button variant="secondary" size="console" onClick={() => restart.mutate()}>Restart now</Button>
    : null

  if (state === 'failed') {
    return (
      <Note tone="failed" role="alert" action={restartNow}>
        The last restart failed: {view.restart.error ?? 'no reason was reported.'} Check the logs with <code className="font-mono">hybro logs</code>.
      </Note>
    )
  }

  if (view.restart_pending) {
    const waiting = names(view.fields.filter(field => field.restart_pending))
    return (
      <Note tone="waiting" action={restartNow}>
        {`Saved, but not in use yet${waiting ? `: ${waiting}` : ''}.`}
        {view.restart.available ? '' : ' Restart Hybro from the terminal to use it.'}
      </Note>
    )
  }

  // In a source checkout a reload does not bring the new values.
  const stale = view.restart.available ? names(view.fields.filter(isStale)) : ''
  if (!stale) return null
  return (
    <Note tone="waiting" action={<Button variant="secondary" size="console" onClick={() => window.location.reload()}>Reload page</Button>}>
      {`Reload this page to use the new ${stale}.`}
    </Note>
  )
}
