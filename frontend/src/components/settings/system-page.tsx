'use client'

import type { ReactNode } from 'react'
import { useSearchParams } from 'next/navigation'
import { CircleCheck, LoaderCircle, RefreshCw, TriangleAlert } from 'lucide-react'
import { ConfirmDialog } from '@/components/confirm-dialog'
import { DetailList } from '@/components/detail-list'
import { FormGroup2 } from '@/components/settings/form-rows'
import { LogsTab } from '@/components/settings/logs-tab'
import { SettingsPage, SettingsQueryState } from '@/components/settings/settings-page'
import { StatusIndicator } from '@/components/status-indicator'
import { Button } from '@/components/ui/button'
import { Tabs, TabsContent, TabsList, TabsTrigger } from '@/components/ui/tabs'
import { isRestarting, useInstanceSettings, useRestartServices, useRestartStarting } from '@/hooks/useInstanceSettings'
import { useServiceChecks, type ServiceState } from '@/hooks/useServiceChecks'
import type { SettingsView, SystemInfo } from '@/lib/api/settings'
import type { StatusView } from '@/lib/status'

const LISTEN: Record<NonNullable<SystemInfo['listen']>, string> = {
  loopback: 'This computer only',
  public: 'Every network of this computer',
}

const SERVICE: Record<ServiceState, StatusView> = {
  ready: { label: 'Ready', tone: 'done' },
  not_ready: { label: 'Not ready', tone: 'failed' },
  checking: { label: 'Checking', tone: 'running' },
  restarting: { label: 'Restarting', tone: 'running' },
}

/** All services in one line. */
function Summary({ states }: { states: ServiceState[] }) {
  const line = 'flex items-center gap-[9px] py-2.5 text-[13.5px] [&>svg]:size-[17px]'
  if (states.includes('not_ready')) {
    return <p role="status" className={`${line} text-status-warning`}><TriangleAlert aria-hidden="true" />Something is not working</p>
  }
  if (states.includes('checking')) {
    return <p role="status" className={`${line} text-muted-foreground`}><LoaderCircle aria-hidden="true" className="motion-safe:animate-spin" />Checking…</p>
  }
  return <p role="status" className={`${line} text-muted-foreground`}><CircleCheck aria-hidden="true" className="text-status-online" />Everything is working</p>
}

/** How it runs, and the restart. */
function ThisHybro({ view: { system, restart }, restarting, onRestart }: { view: SettingsView; restarting: boolean; onRestart: () => void }) {
  const facts: [label: string, value: ReactNode][] = [
    ['Version', `Hybro ${system.version}`],
    ['Runs as', system.deployment === 'image' ? 'Docker image' : 'Source checkout'],
    ...(system.port === null ? [] : [['Port', system.port] as [string, ReactNode]]),
    ...(system.listen === null ? [] : [['Reachable from', LISTEN[system.listen]] as [string, ReactNode]]),
    ['Sign-in', system.auth_mode === 'account' ? 'Owner account' : 'Local user'],
    ['Configuration file', system.config_location],
  ]

  return (
    <>
      <FormGroup2 title="This Hybro">
        <DetailList rows={facts} className="grid-cols-[128px_minmax(0,1fr)]" />
      </FormGroup2>
      <FormGroup2 title="Restart">
        <div className="flex min-h-9 flex-wrap items-center justify-between gap-3.5">
          <span className="min-w-0 flex-[1_1_200px] text-[13px] text-muted-foreground">
            {restart.available
              ? 'Needed after some changes in Settings.'
              : 'Hybro runs from a source checkout here, so it cannot restart itself. Restart it from the terminal you started it in.'}
          </span>
          {restart.available ? (
            <ConfirmDialog
              trigger={<Button variant="secondary" size="console"><RefreshCw aria-hidden="true" />Restart</Button>}
              title="Restart Hybro?"
              text="Hybro is away for a few seconds, and this page connects again by itself. Most agents keep working, but a message that an agent has only just received can fail."
              action="Restart"
              disabled={restarting}
              onConfirm={onRestart}
            />
          ) : null}
        </div>
      </FormGroup2>
    </>
  )
}

function StatusTab() {
  const settings = useInstanceSettings()
  const restart = useRestartServices()
  const starting = useRestartStarting()
  const view = settings.data
  const restarting = isRestarting(view) || starting
  const { backend, mcp, database } = useServiceChecks(restarting)
  const services: [name: string, state: ServiceState][] = [['Backend', backend], ['MCP server', mcp], ['Database', database]]
  return (
    <div>
      {/* The restart note says it then. In a checkout MCP is started apart, so it does not count. */}
      {restarting ? null : <Summary states={view?.system.mcp_available === null ? [backend, database] : [backend, mcp, database]} />}
      <FormGroup2 title="Services">
        {services.map(([name, state]) => (
          <div key={name} className="flex min-h-9 items-center justify-between gap-3.5 text-sm">
            <span>{name}</span>
            <StatusIndicator view={SERVICE[state]} className="gap-[7px] text-[13px]" />
          </div>
        ))}
      </FormGroup2>
      {view ? <ThisHybro view={view} restarting={restarting} onRestart={() => restart.mutate()} /> : <SettingsQueryState query={settings} />}
    </div>
  )
}

const TABS = [['status', 'Status'], ['logs', 'Logs']] as const

/** Whether Hybro works, how it runs, and what happened. The open tab is in the address. */
export function SystemPage() {
  const tab = useSearchParams().get('tab') === 'logs' ? 'logs' : 'status'
  return (
    <SettingsPage title="System" description="Is Hybro working, and what happened?">
      <Tabs
        value={tab}
        // Next follows the browser's own history calls, and asks no server for them.
        onValueChange={next => window.history.pushState(null, '', next === 'logs' ? '?tab=logs' : window.location.pathname)}
        className="gap-6"
      >
        <TabsList
          variant="line"
          aria-label="System"
          className="w-full justify-start gap-[22px] border-b p-0 group-data-[orientation=horizontal]/tabs:h-auto"
        >
          {TABS.map(([value, name]) => (
            <TabsTrigger
              key={value}
              value={value}
              className="h-auto flex-none rounded-none px-0 py-2 pb-2.5 text-[13.5px] font-normal group-data-[orientation=horizontal]/tabs:after:-bottom-px max-md:min-h-11"
            >
              {name}
            </TabsTrigger>
          ))}
        </TabsList>
        <TabsContent value="status"><StatusTab /></TabsContent>
        <TabsContent value="logs"><LogsTab /></TabsContent>
      </Tabs>
    </SettingsPage>
  )
}
