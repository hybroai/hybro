import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
import userEvent from '@testing-library/user-event'
import { cleanup, render, screen, within } from '../../utils/test-utils'
import { ConnectPage } from '@/components/connect/connect-page'
import { clientSetups } from '@/components/connect/client-setups'

const MCP_URL = `${window.location.origin}/mcp`
const nav = vi.hoisted(() => ({ query: '', replace: vi.fn() }))
const plainHttp = vi.hoisted(() => ({ on: false }))
vi.mock('@/lib/plain-http', () => ({ isPlainHttpFromAnotherMachine: () => plainHttp.on }))
vi.mock('@/lib/config', () => ({ publicConfig: () => ({ api_base_url: 'https://hybro.example', api_prefix: '/api/v1' }) }))
vi.mock('next/navigation', () => ({
  useSearchParams: () => new URLSearchParams(nav.query),
  usePathname: () => '/connect',
  useRouter: () => nav,
}))

beforeEach(() => {
  nav.query = ''
  plainHttp.on = false
  vi.stubGlobal('fetch', vi.fn())
})
afterEach(() => {
  cleanup()
  vi.clearAllMocks()
  vi.unstubAllGlobals()
})

const headings = () => screen.getAllByRole('heading', { level: 2 }).map(heading => heading.textContent)
const selected = () => screen.getByRole('tab', { selected: true }).textContent

describe('Connect', () => {
  it('starts with Claude Code: the address, the setup and what the assistant can do', () => {
    render(<ConnectPage />)
    expect(screen.getByRole('heading', { level: 1, name: 'Connect' })).toBeInTheDocument()
    expect(screen.getByText('Connect a program to Hybro, so it can use your agents.')).toBeInTheDocument()
    expect(screen.getByRole('button', { name: 'Create client' })).toBeInTheDocument()
    expect(screen.getAllByRole('tab').map(tab => tab.textContent)).toEqual(['Claude Code', 'Cursor', 'Codex', 'VS Code', 'Other', 'HTTP API'])
    expect(selected()).toBe('Claude Code')
    expect(headings()).toEqual(['Address', 'Add Hybro to Claude Code', 'What the assistant can do'])
    expect(screen.getByText(MCP_URL)).toBeInTheDocument()
    expect(screen.getByText('Run this in a terminal')).toBeInTheDocument()
    expect(screen.getByLabelText('Claude Code setup').textContent).toBe(clientSetups(MCP_URL)[0].snippet)
    expect(screen.getByText('Replace <client token> with the token you got when you created the client.')).toBeInTheDocument()
    expect([...document.querySelectorAll('dt')].map(term => [term.textContent, term.nextElementSibling!.textContent])).toEqual([
      ['find_agents', 'Find the agents that fit a task'],
      ['get_agent', 'Read what an agent can do before choosing it'],
      ['send_message', 'Give a task to an agent, or continue one'],
      ['check_session', 'See whether the agent is done, or the message waits for your approval'],
    ])
    // It needs no answer of Hybro.
    expect(fetch).not.toHaveBeenCalled()
  })

  it.each([
    ['with=cursor', 'Cursor', 'Add Hybro to Cursor'],
    ['with=codex', 'Codex', 'Add Hybro to Codex'],
    ['with=vscode', 'VS Code', 'Add Hybro to VS Code'],
    ['with=other', 'Other', 'Add Hybro to another program'],
    ['with=claude-code', 'Claude Code', 'Add Hybro to Claude Code'],
    ['with=no-such-program', 'Claude Code', 'Add Hybro to Claude Code'],
  ])('at ?%s shows %s', (query, program, title) => {
    nav.query = query
    render(<ConnectPage />)
    expect(selected()).toBe(program)
    expect(headings()[1]).toBe(title)
  })

  it('at ?with=http shows the API address and four requests, and no tools', () => {
    nav.query = 'with=http'
    render(<ConnectPage />)
    expect(selected()).toBe('HTTP API')
    expect(headings()).toEqual(['Address', 'Find an agent', 'Send a message', 'Check a session', 'Follow a session'])
    expect(screen.getByText('https://hybro.example/api/v1')).toBeInTheDocument()
    expect(screen.getByText(/sessions\/messages/)).toHaveTextContent("--header 'Authorization: Bearer <client token>'")
    expect(screen.getByText(/^Replace <client token>/)).toBeInTheDocument()
  })

  it('keeps the tab in the address', async () => {
    const user = userEvent.setup()
    render(<ConnectPage />)
    await user.click(screen.getByRole('tab', { name: 'Codex' }))
    expect(nav.replace).toHaveBeenLastCalledWith('/connect?with=codex', { scroll: false })
  })

  it('goes back to the plain address for the first tab', async () => {
    nav.query = 'with=http'
    const user = userEvent.setup()
    render(<ConnectPage />)
    await user.click(screen.getByRole('tab', { name: 'Claude Code' }))
    expect(nav.replace).toHaveBeenLastCalledWith('/connect', { scroll: false })
  })

  it('copies the address and a setup, and says so', async () => {
    const user = userEvent.setup()
    const writeText = vi.spyOn(navigator.clipboard, 'writeText')
    render(<ConnectPage />)
    await user.click(screen.getByRole('button', { name: 'Copy address' }))
    expect(writeText).toHaveBeenLastCalledWith(MCP_URL)
    expect(await screen.findByText('Address copied')).toBeInTheDocument()
    await user.click(screen.getByRole('button', { name: 'Copy Claude Code setup' }))
    expect(writeText).toHaveBeenLastCalledWith(clientSetups(MCP_URL)[0].snippet)
    expect(await screen.findByText('Claude Code setup copied')).toBeInTheDocument()
    expect(screen.queryByText('Address copied')).toBeNull()
    // The address of another tab can be another text.
    await user.click(screen.getByRole('button', { name: 'Copy address' }))
    expect(await screen.findByText('Address copied')).toBeInTheDocument()
    await user.click(screen.getByRole('tab', { name: 'HTTP API' }))
    expect(screen.queryByText('Address copied')).toBeNull()
  })

  it('selects the text when it cannot copy', async () => {
    const user = userEvent.setup()
    vi.spyOn(navigator.clipboard, 'writeText').mockRejectedValue(new Error('Denied'))
    render(<ConnectPage />)
    await user.click(screen.getByRole('button', { name: 'Copy Claude Code setup' }))
    expect(await screen.findByRole('alert')).toHaveTextContent("Couldn't copy. The text is selected, so you can copy it yourself.")
    expect(window.getSelection()!.toString()).toBe(clientSetups(MCP_URL)[0].snippet)
    expect(screen.queryByText(/copied$/)).toBeNull()
  })

  it('warns on a page that came over plain HTTP from another machine', () => {
    render(<ConnectPage />)
    expect(screen.queryByText('This page is not encrypted')).toBeNull()
    cleanup()
    plainHttp.on = true
    render(<ConnectPage />)
    expect(within(screen.getByRole('alert')).getByText('This page is not encrypted')).toBeInTheDocument()
  })
})
