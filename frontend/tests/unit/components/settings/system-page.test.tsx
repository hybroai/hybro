import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
import { http, HttpResponse } from 'msw'
import { QueryClient, QueryClientProvider } from '@tanstack/react-query'
import { cleanup, fireEvent, render, screen, waitFor } from '@testing-library/react'
import type React from 'react'
import { server } from '../../../setup/msw-server'
import { stubFetchWithoutSignal } from '../../../utils/fetch-without-signal'
import { FIELDS, settingsView } from '../../../fixtures/instance-settings'
import { getApiUrl } from '@/lib/utils'
import type { SettingsView } from '@/lib/api/settings'
import { SystemSection } from '@/components/settings/system-section'

// Every settings and setup route is mocked; nothing reaches a backend.
let view: SettingsView
let puts: unknown[]
let restarts: number

function renderWithClient(node: React.ReactNode) {
  const queryClient = new QueryClient({ defaultOptions: { queries: { retry: false } } })
  const result = render(<QueryClientProvider client={queryClient}>{node}</QueryClientProvider>)
  return { ...result, queryClient }
}

const renderWith = (node: React.ReactNode) => renderWithClient(node)

beforeEach(() => {
  view = settingsView()
  puts = []
  restarts = 0
  stubFetchWithoutSignal()
  server.use(
    http.get(getApiUrl('settings'), () => HttpResponse.json(view)),
    http.put(getApiUrl('settings'), async ({ request }) => {
      const body = await request.json() as { values: Record<string, unknown> }
      puts.push(body)
      const changed = Object.keys(body.values)
      const restartRequired = changed.some(key => FIELDS.find(f => f.key === key)?.apply === 'restart')
      view = settingsView({ revision: 'rev-2', restart_pending: restartRequired }, FIELDS.map(f => (
        f.key in body.values ? { ...f, value: body.values[f.key] as never, source: 'config', restart_pending: f.apply === 'restart' } : f
      )))
      return HttpResponse.json({ changed, restart_required: restartRequired, settings: view })
    }),
    http.post(getApiUrl('settings/restart'), () => {
      restarts += 1
      view = { ...view, restart: { available: true, state: 'requested', error: null, updated_at: 1 } }
      return HttpResponse.json({ restart: view.restart }, { status: 202 })
    }),
  )
})

afterEach(() => {
  cleanup()
  vi.restoreAllMocks()
  vi.unstubAllGlobals()
})

describe('SystemSection', () => {
  it('shows how the instance runs and a restart button, without notes or config notices', async () => {
    view = settingsView({ notices: [{ code: 'unlisted_fields', fields: ['backend.local_agent_discovery_excluded_ports'], message: 'These keys are set in config.json but cannot be edited on this page.' }] })
    renderWith(<SystemSection />)
    expect(await screen.findByText('Hybro 0.4.7')).toBeInTheDocument()
    expect(screen.getByText('Docker image')).toBeInTheDocument()
    expect(screen.getByText('3100')).toBeInTheDocument()
    expect(screen.getByText('This computer only')).toBeInTheDocument()
    expect(screen.getByText('~/.hybro/config.json')).toBeInTheDocument()
    expect(screen.getByText('Owner account')).toBeInTheDocument()
    expect(screen.queryByText(/Reachable/)).not.toBeInTheDocument()
    expect(screen.queryByText(/hybro --port/)).not.toBeInTheDocument()
    expect(screen.queryByText(/auth\.json/)).not.toBeInTheDocument()
    expect(screen.queryByText('Notices from config.json')).not.toBeInTheDocument()
    expect(screen.queryByText('backend.local_agent_discovery_excluded_ports')).not.toBeInTheDocument()
    fireEvent.click(screen.getByRole('button', { name: 'Restart Hybro' }))
    await waitFor(() => expect(restarts).toBe(1))
  })

  it('has no restart button in a source checkout', async () => {
    view = settingsView({
      restart: { available: false, state: 'idle', error: null, updated_at: null },
      system: { ...settingsView().system, deployment: 'checkout', port: null, listen: null },
    })
    renderWith(<SystemSection />)
    expect(await screen.findByText('Source checkout')).toBeInTheDocument()
    expect(screen.queryByRole('button', { name: 'Restart Hybro' })).not.toBeInTheDocument()
  })
})
