import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
import { http, HttpResponse } from 'msw'
import userEvent from '@testing-library/user-event'
import { cleanup, render, screen, waitFor, within } from '../../utils/test-utils'
import { server } from '../../setup/msw-server'
import { stubFetchWithoutSignal } from '../../utils/fetch-without-signal'
import { getApiUrl } from '@/lib/utils'
import { ConnectPage } from '@/components/connect/connect-page'
import type { ClientView } from '@/lib/api/clients'

vi.mock('@/lib/config', () => ({ publicConfig: () => ({ api_base_url: 'https://hybro.example', api_prefix: '/api/v1' }) }))
const push = vi.fn()
vi.mock('next/navigation', () => ({ useRouter: () => ({ push }) }))
vi.mock('next/link', () => ({
  default: ({ children, href, ...props }: React.ComponentProps<'a'>) => <a href={String(href)} {...props}>{children}</a>,
}))

// Obviously fake tokens, as the backend returns them once.
const TOKEN = 'hybro_client_fake-created-token-0001'
const ROTATED = 'hybro_client_fake-rotated-token-0002'
const CI: ClientView = {
  client_id: 'client_ci',
  name: 'CI bot',
  has_token: true,
  answer_grant: false,
  token_last4: 'c1c1',
  created_at: '2026-11-18T10:00:00Z',
  last_used_at: '2026-11-20T09:30:00Z',
  last_used_via: 'api',
  revoked_at: null,
  managed: false,
}
const OLD: ClientView = { ...CI, client_id: 'client_old', name: 'Old laptop', has_token: false, token_last4: null, last_used_at: null, last_used_via: null, revoked_at: '2026-11-19T10:00:00Z' }
const CLAUDE: ClientView = { ...CI, client_id: 'client_claude', name: 'Claude Code', token_last4: 'cl4d', last_used_via: 'mcp' }

type Requirement = { required: boolean; started_off: boolean; updated_at: string }
const state = { clients: [CI, OLD] as ClientView[], requirement: { required: true, started_off: false, updated_at: '2026-11-20T00:00:00Z' } as Requirement, puts: [] as unknown[], grants: [] as unknown[], grantRefusal: null as null | { status: number; code: string }, lists: 0 }

beforeEach(() => {
  state.clients = [CI, OLD]
  state.requirement = { required: true, started_off: false, updated_at: '2026-11-20T00:00:00Z' }
  state.puts = []
  state.grants = []
  state.grantRefusal = null
  state.lists = 0
  window.localStorage.clear()
  stubFetchWithoutSignal()
  Object.defineProperty(navigator, 'clipboard', { configurable: true, value: { writeText: vi.fn().mockResolvedValue(undefined) } })
  server.use(
    http.get(getApiUrl('clients'), () => {
      state.lists += 1
      return HttpResponse.json({ clients: state.clients })
    }),
    http.put(getApiUrl('clients/:clientId/answer-grant'), async ({ request, params }) => {
      const body = await request.json() as { granted: boolean }
      state.grants.push({ client_id: params.clientId, ...body })
      if (state.grantRefusal) {
        const { status, code } = state.grantRefusal
        return HttpResponse.json({ detail: { code, message: 'Backend text that is not shown.' } }, { status })
      }
      state.clients = state.clients.map(client => client.client_id === params.clientId ? { ...client, answer_grant: body.granted } : client)
      return HttpResponse.json(state.clients.find(client => client.client_id === params.clientId))
    }),
    http.get(getApiUrl('clients/token-requirement'), () => HttpResponse.json(state.requirement)),
    http.put(getApiUrl('clients/token-requirement'), async ({ request }) => {
      const body = await request.json() as { required: boolean }
      state.puts.push(body)
      state.requirement = { ...state.requirement, required: body.required, updated_at: '2026-11-20T12:00:00Z' }
      return HttpResponse.json(state.requirement)
    }),
    http.post(getApiUrl('clients'), async ({ request }) => {
      const { name } = await request.json() as { name: string }
      const created = { ...CI, client_id: 'client_new', name, token_last4: TOKEN.slice(-4), last_used_at: null }
      state.clients = [...state.clients, created]
      return HttpResponse.json({ ...created, token: TOKEN }, { status: 201 })
    }),
    http.post(getApiUrl('clients/client_ci/rotate'), () => HttpResponse.json({ ...CI, token_last4: ROTATED.slice(-4), token: ROTATED })),
    http.post(getApiUrl('clients/client_ci/revoke'), () => {
      state.clients = state.clients.map(client => client.client_id === 'client_ci' ? { ...client, has_token: false, token_last4: null } : client)
      return HttpResponse.json(state.clients[0])
    }),
    http.patch(getApiUrl('clients/client_ci'), async ({ request }) => {
      const { name } = await request.json() as { name: string }
      state.clients = state.clients.map(client => client.client_id === 'client_ci' ? { ...client, name } : client)
      return HttpResponse.json(state.clients[0])
    }),
  )
})

afterEach(() => {
  cleanup()
  vi.unstubAllGlobals()
})

const table = () => screen.findByRole('table', { name: 'Clients' })

describe('Clients tab', () => {
  it('is the first tab, and the list shows name, token end, last use and creation', async () => {
    render(<ConnectPage kind="clients" />)
    expect(screen.getAllByRole('tab').map(tab => tab.textContent)).toEqual(['Clients', 'MCP', 'API'])
    expect(screen.getByRole('tab', { name: 'Clients' })).toHaveAttribute('aria-selected', 'true')
    const list = await table()
    const ci = (await within(list).findByText('CI bot')).closest('tr')!
    expect(within(ci).getByLabelText('Token ending in c1c1')).toHaveTextContent('…c1c1')
    const times = [...ci.querySelectorAll('time')].map(time => time.getAttribute('datetime'))
    expect(times).toEqual([CI.last_used_at, CI.created_at])
    expect(within(ci).getByRole('link', { name: 'Sessions' })).toHaveAttribute('href', '/sessions?client=client_ci')
    const old = within(list).getByText('Old laptop').closest('tr')!
    expect(within(old).getAllByText('Revoked').length).toBeGreaterThan(0)
    expect(within(old).getByText('Never')).toBeInTheDocument()
  })

  it('shows how each client last connected, over the API or MCP', async () => {
    state.clients = [CI, CLAUDE, OLD]
    render(<ConnectPage kind="clients" />)
    const list = await table()
    expect(within(list).getByRole('columnheader', { name: 'Connects through' })).toBeInTheDocument()
    const cell = (name: string) => {
      const row = within(list).getByText(name).closest('tr')!
      return within(row).getByTestId('client-via')
    }
    await within(list).findByText('CI bot')
    expect(cell('CI bot')).toHaveTextContent('API')
    expect(cell('Claude Code')).toHaveTextContent('MCP')
    // Never used: nothing to show.
    expect(cell('Old laptop')).toHaveAccessibleName('Not known')
  })

  it('shows an empty state and a retryable error', async () => {
    state.clients = []
    render(<ConnectPage kind="clients" />)
    expect(await screen.findByText(/No clients yet/)).toBeInTheDocument()
    cleanup()
    server.use(http.get(getApiUrl('clients'), () => HttpResponse.json({ detail: 'x' }, { status: 500 })))
    render(<ConnectPage kind="clients" />)
    expect(await screen.findByText("Clients couldn't load.")).toBeInTheDocument()
    expect(screen.getByRole('button', { name: 'Retry' })).toBeInTheDocument()
  })

  it('creates a client and shows its token once, with snippets that contain it', async () => {
    const user = userEvent.setup()
    // user-event installs its own clipboard; watch that one.
    const writeText = vi.spyOn(navigator.clipboard, 'writeText')
    render(<ConnectPage kind="clients" />)
    await user.click(screen.getByRole('button', { name: 'Create client' }))
    const dialog = await screen.findByRole('dialog')
    await user.type(within(dialog).getByLabelText('Name'), 'Nightly job')
    await user.click(within(dialog).getByRole('button', { name: 'Create' }))
    expect(await within(dialog).findByText('Token for Nightly job')).toBeInTheDocument()
    expect(within(dialog).getByLabelText('Client token')).toHaveTextContent(TOKEN)
    expect(within(dialog).getByLabelText('Claude Code command')).toHaveTextContent(`--header 'Authorization: Bearer ${TOKEN}'`)
    expect(within(dialog).getByLabelText('API request')).toHaveTextContent(`Authorization: Bearer ${TOKEN}`)
    await user.click(within(dialog).getByRole('button', { name: 'Copy token' }))
    expect(writeText).toHaveBeenLastCalledWith(TOKEN)
    // Never kept in the browser or the address.
    expect(JSON.stringify({ ...window.localStorage })).not.toContain(TOKEN)
    expect(JSON.stringify({ ...window.sessionStorage })).not.toContain(TOKEN)
    expect(window.location.href).not.toContain(TOKEN)

    await user.click(within(dialog).getByRole('button', { name: 'Done' }))
    await waitFor(() => expect(screen.queryByRole('dialog')).toBeNull())
    expect(document.body.textContent).not.toContain(TOKEN)
    expect(await within(await table()).findByText('Nightly job')).toBeInTheDocument()
    // Reopening starts empty: the token is gone.
    await user.click(screen.getByRole('button', { name: 'Create client' }))
    expect(within(await screen.findByRole('dialog')).getByLabelText('Name')).toHaveValue('')
    expect(document.body.textContent).not.toContain(TOKEN)
  })

  it('offers the MCP snippet on every listener', async () => {
    const user = userEvent.setup()
    render(<ConnectPage kind="clients" />)
    await user.click(screen.getByRole('button', { name: 'Create client' }))
    const dialog = await screen.findByRole('dialog')
    await user.type(within(dialog).getByLabelText('Name'), 'Nightly job')
    await user.click(within(dialog).getByRole('button', { name: 'Create' }))
    await within(dialog).findByLabelText('Client token')
    expect(within(dialog).getByLabelText('Claude Code command')).toBeInTheDocument()
    expect(within(dialog).getByLabelText('API request')).toBeInTheDocument()
  })

  it('rotates after a confirmation and shows the new token once', async () => {
    const user = userEvent.setup()
    render(<ConnectPage kind="clients" />)
    await within(await table()).findByText('CI bot')
    await user.click(screen.getByRole('button', { name: 'Actions for CI bot' }))
    await user.click(await screen.findByRole('menuitem', { name: 'Rotate token' }))
    const confirm = await screen.findByRole('alertdialog')
    expect(confirm).toHaveTextContent('stops working at once')
    await user.click(within(confirm).getByRole('button', { name: 'Rotate token' }))
    const shown = await screen.findByRole('dialog')
    expect(within(shown).getByLabelText('Client token')).toHaveTextContent(ROTATED)
    await user.click(within(shown).getByRole('button', { name: 'Done' }))
    await waitFor(() => expect(document.body.textContent).not.toContain(ROTATED))
  })

  it('cannot be closed while a create is in flight, so its token is never lost', async () => {
    let answer: () => void = () => {}
    const answered = new Promise<void>(resolve => { answer = resolve })
    server.use(http.post(getApiUrl('clients'), async () => {
      await answered
      return HttpResponse.json({ ...CI, client_id: 'client_new', name: 'Nightly job', token: TOKEN }, { status: 201 })
    }))
    const user = userEvent.setup()
    render(<ConnectPage kind="clients" />)
    await user.click(screen.getByRole('button', { name: 'Create client' }))
    const dialog = await screen.findByRole('dialog')
    await user.type(within(dialog).getByLabelText('Name'), 'Nightly job')
    await user.click(within(dialog).getByRole('button', { name: 'Create' }))
    await waitFor(() => expect(within(dialog).getByRole('button', { name: 'Cancel' })).toBeDisabled())
    await user.keyboard('{Escape}')
    expect(screen.getByRole('dialog')).toBeInTheDocument()
    answer()
    expect(await within(dialog).findByLabelText('Client token')).toHaveTextContent(TOKEN)
  })

  it('cannot be closed while the rotation is in flight, so the new token is never lost', async () => {
    let answer: () => void = () => {}
    const answered = new Promise<void>(resolve => { answer = resolve })
    server.use(http.post(getApiUrl('clients/client_ci/rotate'), async () => {
      await answered
      return HttpResponse.json({ ...CI, token_last4: ROTATED.slice(-4), token: ROTATED })
    }))
    const user = userEvent.setup()
    render(<ConnectPage kind="clients" />)
    await within(await table()).findByText('CI bot')
    await user.click(screen.getByRole('button', { name: 'Actions for CI bot' }))
    await user.click(await screen.findByRole('menuitem', { name: 'Rotate token' }))
    const confirm = await screen.findByRole('alertdialog')
    await user.click(within(confirm).getByRole('button', { name: 'Rotate token' }))
    await waitFor(() => expect(within(confirm).getByRole('button', { name: 'Cancel' })).toBeDisabled())
    await user.keyboard('{Escape}')
    expect(screen.getByRole('alertdialog')).toBeInTheDocument()
    answer()
    expect(within(await screen.findByRole('dialog')).getByLabelText('Client token')).toHaveTextContent(ROTATED)
  })

  it('revokes after a confirmation that says it cannot be undone', async () => {
    const user = userEvent.setup()
    render(<ConnectPage kind="clients" />)
    await within(await table()).findByText('CI bot')
    await user.click(screen.getByRole('button', { name: 'Actions for CI bot' }))
    await user.click(await screen.findByRole('menuitem', { name: 'Revoke' }))
    const confirm = await screen.findByRole('alertdialog')
    expect(confirm).toHaveTextContent('cannot be undone')
    await user.click(within(confirm).getByRole('button', { name: 'Revoke' }))
    await waitFor(() => expect(screen.queryByRole('alertdialog')).toBeNull())
    const row = (await within(await table()).findByText('CI bot')).closest('tr')!
    await waitFor(() => expect(within(row).getAllByText('Revoked').length).toBeGreaterThan(0))
  })

  it('renames a client', async () => {
    const user = userEvent.setup()
    render(<ConnectPage kind="clients" />)
    await within(await table()).findByText('CI bot')
    await user.click(screen.getByRole('button', { name: 'Actions for CI bot' }))
    await user.click(await screen.findByRole('menuitem', { name: 'Rename' }))
    const dialog = await screen.findByRole('dialog')
    const field = within(dialog).getByLabelText('Name')
    await user.clear(field)
    await user.type(field, 'Release bot')
    await user.click(within(dialog).getByRole('button', { name: 'Save' }))
    expect(await within(await table()).findByText('Release bot')).toBeInTheDocument()
  })
})

describe('the token requirement', () => {
  it('asks before turning it off, states the consequence, and applies it', async () => {
    const user = userEvent.setup()
    render(<ConnectPage kind="clients" />)
    const toggle = await screen.findByRole('switch', { name: 'Require a client token' })
    expect(toggle).toBeChecked()
    expect(toggle).toHaveAccessibleDescription('On: every Client API and MCP request needs a valid client token.')
    await user.click(toggle)
    const confirm = await screen.findByRole('alertdialog')
    expect(confirm).toHaveTextContent('Any app, assistant, or script that can reach this Hybro can send work to your agents without a token.')
    await user.click(within(confirm).getByRole('button', { name: 'Cancel' }))
    expect(state.puts).toEqual([])
    expect(toggle).toBeChecked()

    await user.click(toggle)
    await user.click(within(await screen.findByRole('alertdialog')).getByRole('button', { name: 'Stop requiring' }))
    await waitFor(() => expect(state.puts).toEqual([{ required: false }]))
    await waitFor(() => expect(screen.getByRole('switch', { name: 'Require a client token' })).not.toBeChecked())
    expect(screen.getByRole('switch', { name: 'Require a client token' })).toHaveAccessibleDescription(
      'Off: requests without a token are accepted, so any app, assistant, or script that can reach Hybro can use your agents.',
    )
    // The banner shows once the requirement is off.
    expect(await screen.findByTestId('token-requirement-banner')).toBeInTheDocument()
  })

  it('asks before turning it on, saying clients without a token are refused', async () => {
    state.requirement = { required: false, started_off: true, updated_at: '2026-11-20T00:00:00Z' }
    const user = userEvent.setup()
    render(<ConnectPage kind="clients" />)
    await user.click(await screen.findByRole('switch', { name: 'Require a client token' }))
    const confirm = await screen.findByRole('alertdialog')
    expect(confirm).toHaveTextContent('Client API and MCP clients without a token are refused')
    await user.click(within(confirm).getByRole('button', { name: 'Require tokens' }))
    await waitFor(() => expect(state.puts).toEqual([{ required: true }]))
    await waitFor(() => expect(screen.queryByTestId('token-requirement-banner')).toBeNull())
  })

  it('shows a dismissable banner on every Connect tab while off, with a dialog that holds the switch', async () => {
    state.requirement = { required: false, started_off: false, updated_at: '2026-11-20T00:00:00Z' }
    const user = userEvent.setup()
    render(<ConnectPage kind="mcp" />)
    const banner = await screen.findByTestId('token-requirement-banner')
    expect(banner).toHaveTextContent('Client tokens are not required')
    await user.click(within(banner).getByRole('button', { name: 'Learn more' }))
    const dialog = await screen.findByRole('dialog', { name: 'Requests without a client token' })
    expect(dialog).toHaveTextContent('A client token identifies the app, assistant, or script that sends each step')
    expect(dialog).toHaveTextContent('Create a client on the Clients tab for each connected app, assistant, or script')
    expect(within(dialog).getByRole('switch', { name: 'Require a client token' })).not.toBeChecked()
    await user.keyboard('{Escape}')
    await user.click(within(screen.getByTestId('token-requirement-banner')).getByRole('button', { name: 'Dismiss' }))
    expect(screen.queryByTestId('token-requirement-banner')).toBeNull()
    cleanup()
    render(<ConnectPage kind="api" />)
    await screen.findByRole('tab', { name: 'API' })
    await new Promise(resolve => setTimeout(resolve, 20))
    expect(screen.queryByTestId('token-requirement-banner')).toBeNull()
  })

  it('shows the banner again after the requirement is turned off again', async () => {
    state.requirement = { required: false, started_off: false, updated_at: '2026-11-20T00:00:00Z' }
    window.localStorage.setItem('hybro.token-requirement.banner-dismissed', '2026-11-19T00:00:00Z')
    render(<ConnectPage kind="api" />)
    expect(await screen.findByTestId('token-requirement-banner')).toBeInTheDocument()
  })

  it('shows no banner while tokens are required', async () => {
    render(<ConnectPage kind="mcp" />)
    await screen.findByRole('tab', { name: 'MCP' })
    await new Promise(resolve => setTimeout(resolve, 20))
    expect(screen.queryByTestId('token-requirement-banner')).toBeNull()
  })
})

const HELP = 'This client can approve or reject permission questions (a check rule\'s ask and an agent\'s own approval question) in its own sessions. Other questions stay with you.'
const grantSwitch = (name: string) => screen.findByRole('switch', { name: `${name} can answer permission questions` })

describe('the answer grant', () => {
  it('has a switch for each active client, described in plain words, and none for a revoked or built-in one', async () => {
    state.clients = [CI, OLD, { ...CI, client_id: 'no_token', name: 'No token', has_token: false, token_last4: null }]
    render(<ConnectPage kind="clients" />)
    const toggle = await grantSwitch('CI bot')
    expect(toggle).not.toBeChecked()
    expect(toggle).toHaveAccessibleDescription(HELP)
    const list = await table()
    expect(within(list).getAllByRole('switch')).toHaveLength(1)
    expect(within(within(list).getByText('Old laptop').closest('tr')!).queryByRole('switch')).toBeNull()
    expect(within(within(list).getByText('No token').closest('tr')!).queryByRole('switch')).toBeNull()
  })

  it('asks before turning it on, and applies it on confirmation', async () => {
    const user = userEvent.setup()
    render(<ConnectPage kind="clients" />)
    const toggle = await grantSwitch('CI bot')
    await user.click(toggle)
    const confirm = await screen.findByRole('alertdialog', { name: 'Let CI bot answer permission questions?' })
    expect(confirm).toHaveTextContent('Other questions stay with you.')
    await user.click(within(confirm).getByRole('button', { name: 'Cancel' }))
    expect(state.grants).toEqual([])
    expect(toggle).not.toBeChecked()

    await user.click(toggle)
    await user.click(within(await screen.findByRole('alertdialog')).getByRole('button', { name: 'Allow' }))
    await waitFor(() => expect(state.grants).toEqual([{ client_id: 'client_ci', granted: true }]))
    await waitFor(async () => expect(await grantSwitch('CI bot')).toBeChecked())
  })

  it('turns it off at once, without asking', async () => {
    state.clients = [{ ...CI, answer_grant: true }, OLD]
    const user = userEvent.setup()
    render(<ConnectPage kind="clients" />)
    const toggle = await grantSwitch('CI bot')
    expect(toggle).toBeChecked()
    await user.click(toggle)
    expect(screen.queryByRole('alertdialog')).toBeNull()
    await waitFor(() => expect(state.grants).toEqual([{ client_id: 'client_ci', granted: false }]))
    await waitFor(async () => expect(await grantSwitch('CI bot')).not.toBeChecked())
  })

  it('works from the keyboard', async () => {
    const user = userEvent.setup()
    render(<ConnectPage kind="clients" />)
    const toggle = await grantSwitch('CI bot')
    toggle.focus()
    await user.keyboard(' ')
    const confirm = await screen.findByRole('alertdialog')
    await waitFor(() => expect(within(confirm).getByRole('button', { name: 'Cancel' })).toHaveFocus())
    await user.tab()
    expect(within(confirm).getByRole('button', { name: 'Allow' })).toHaveFocus()
    await user.keyboard('{Enter}')
    await waitFor(() => expect(state.grants).toEqual([{ client_id: 'client_ci', granted: true }]))
    await waitFor(async () => expect(await grantSwitch('CI bot')).toBeChecked())
    // Focus comes back to the switch, so the keyboard user keeps their place.
    await waitFor(async () => expect(await grantSwitch('CI bot')).toHaveFocus())

    await user.keyboard(' ')
    await waitFor(() => expect(state.grants).toHaveLength(2))
    await waitFor(async () => expect(await grantSwitch('CI bot')).not.toBeChecked())
    expect(await grantSwitch('CI bot')).toHaveFocus()
  })

  it('keeps focus on the switch after a cancelled confirmation', async () => {
    const user = userEvent.setup()
    render(<ConnectPage kind="clients" />)
    const toggle = await grantSwitch('CI bot')
    toggle.focus()
    await user.keyboard(' ')
    await screen.findByRole('alertdialog')
    await user.keyboard('{Escape}')
    await waitFor(() => expect(screen.queryByRole('alertdialog')).toBeNull())
    await waitFor(() => expect(toggle).toHaveFocus())
    expect(state.grants).toEqual([])
  })

  it.each([
    [404, 'client_not_found', 'This client no longer exists. The list is up to date again.'],
    [409, 'client_revoked', 'This client is revoked or built in, so it cannot answer questions. The list is up to date again.'],
    [409, 'client_built_in', 'This client is revoked or built in, so it cannot answer questions. The list is up to date again.'],
  ])('a %i (%s) shows fixed text and reloads the list', async (status, code, text) => {
    state.grantRefusal = { status, code }
    state.clients = [{ ...CI, answer_grant: true }, OLD]
    const user = userEvent.setup()
    render(<ConnectPage kind="clients" />)
    await user.click(await grantSwitch('CI bot'))
    expect(await screen.findByRole('alert')).toHaveTextContent(text)
    expect(screen.queryByText('Backend text that is not shown.')).toBeNull()
    await waitFor(() => expect(state.lists).toBeGreaterThanOrEqual(2))
  })
})

describe('the answer grant while a change is in flight', () => {
  it('ignores another change to the same client until its request ends', async () => {
    let release: () => void = () => undefined
    const held = new Promise<void>(resolve => { release = resolve })
    state.clients = [{ ...CI, answer_grant: true }, { ...CLAUDE, answer_grant: true }, OLD]
    server.use(http.put(getApiUrl('clients/client_ci/answer-grant'), async ({ request }) => {
      state.grants.push({ client_id: 'client_ci', ...(await request.json() as object) })
      await held
      state.clients = state.clients.map(client => client.client_id === 'client_ci' ? { ...client, answer_grant: false } : client)
      return HttpResponse.json(state.clients[0])
    }))
    const user = userEvent.setup()
    render(<ConnectPage kind="clients" />)
    await user.click(await grantSwitch('CI bot'))
    await waitFor(() => expect(state.grants).toHaveLength(1))
    // Another client's change does not free the first one.
    await user.click(await grantSwitch('Claude Code'))
    await waitFor(() => expect(state.grants).toHaveLength(2))
    await user.click(await grantSwitch('CI bot'))
    expect(screen.queryByRole('alertdialog')).toBeNull()
    expect(state.grants).toHaveLength(2)
    expect(await grantSwitch('CI bot')).toHaveAttribute('aria-busy', 'true')

    release()
    await waitFor(async () => expect(await grantSwitch('CI bot')).not.toBeChecked())
    expect(await grantSwitch('CI bot')).not.toHaveAttribute('aria-busy')
  })
})

describe('a client Hybro manages', () => {
  const MANAGED: ClientView = { ...CI, client_id: 'hybro_orchestrator', name: 'Hybro Orchestrator Agent', answer_grant: true, token_last4: 'orch', managed: true }

  it('is marked, keeps its Sessions link, and shows its grant on a disabled switch', async () => {
    state.clients = [MANAGED, CI]
    render(<ConnectPage kind="clients" />)
    const list = await table()
    const row = (await within(list).findByText('Hybro Orchestrator Agent')).closest('tr')!
    expect(within(row).getByText('Managed by Hybro')).toBeInTheDocument()
    expect(within(row).getByRole('link', { name: 'Sessions' })).toHaveAttribute('href', '/sessions?client=hybro_orchestrator')
    const toggle = await grantSwitch('Hybro Orchestrator Agent')
    expect(toggle).toBeChecked()
    expect(toggle).toBeDisabled()
    expect(toggle).toHaveAccessibleDescription(HELP)
    // An owner's client is not marked.
    const ci = within(list).getByText('CI bot').closest('tr')!
    expect(within(ci).queryByText('Managed by Hybro')).toBeNull()
    expect(await grantSwitch('CI bot')).toBeEnabled()
  })

  it('offers rename, rotate and revoke disabled, and none of them sends a request', async () => {
    const user = userEvent.setup()
    const changes: string[] = []
    server.use(
      http.patch(getApiUrl('clients/hybro_orchestrator'), () => { changes.push('rename'); return HttpResponse.json(MANAGED) }),
      http.post(getApiUrl('clients/hybro_orchestrator/rotate'), () => { changes.push('rotate'); return HttpResponse.json(MANAGED) }),
      http.post(getApiUrl('clients/hybro_orchestrator/revoke'), () => { changes.push('revoke'); return HttpResponse.json(MANAGED) }),
    )
    state.clients = [MANAGED]
    render(<ConnectPage kind="clients" />)
    await within(await table()).findByText('Hybro Orchestrator Agent')
    for (const name of ['Rename', 'Rotate token', 'Revoke']) {
      await user.click(screen.getByRole('button', { name: 'Actions for Hybro Orchestrator Agent' }))
      const item = await screen.findByRole('menuitem', { name })
      expect(item).toHaveAttribute('aria-disabled', 'true')
      await user.click(item)
      expect(screen.queryByRole('dialog')).toBeNull()
      expect(screen.queryByRole('alertdialog')).toBeNull()
      await user.keyboard('{Escape}')
    }
    await user.click(await grantSwitch('Hybro Orchestrator Agent'))
    expect(screen.queryByRole('alertdialog')).toBeNull()
    expect(changes).toEqual([])
    expect(state.grants).toEqual([])
  })

  it('leaves an owner\'s client actions enabled', async () => {
    const user = userEvent.setup()
    render(<ConnectPage kind="clients" />)
    await within(await table()).findByText('CI bot')
    await user.click(screen.getByRole('button', { name: 'Actions for CI bot' }))
    for (const name of ['Rename', 'Rotate token', 'Revoke']) {
      expect(await screen.findByRole('menuitem', { name })).not.toHaveAttribute('aria-disabled')
    }
  })
})
