import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
import { QueryClient, QueryClientProvider } from '@tanstack/react-query'
import { act, cleanup, render, screen, waitFor } from '@testing-library/react'
import userEvent from '@testing-library/user-event'
import { ApiError } from '@/lib/api-client'

const nav = vi.hoisted(() => ({ replace: vi.fn() }))
const api = vi.hoisted(() => ({ registerAgent: vi.fn(), discoverLocalAgents: vi.fn() }))
const inspection = vi.hoisted(() => ({ inspectAgentCard: vi.fn(), inspectA2AConnection: vi.fn() }))
vi.mock('next/navigation', () => ({ useRouter: () => nav }))
vi.mock('@/lib/api/agent', async original => ({ ...await original<object>(), ...api }))
vi.mock('@/lib/api/inspection', () => inspection)
vi.mock('sonner', () => ({ toast: { success: vi.fn(), error: vi.fn() } }))

import { toast } from 'sonner'
import { AddAgentDialog } from '@/components/agents/add-agent-dialog'

const URL_A = 'https://a.example/secret-path'
const card = (more: object = {}) => ({
  name: 'Support Agent', description: 'Answers customers.', version: '1.0.0', url: URL_A,
  skills: [{ id: 's', name: 'Answer a customer', description: '', tags: [], examples: ['Where is my parcel?'] }, { id: 't', name: 'Open a ticket', description: '', tags: [] }],
  ...more,
})
const good = (more?: object) => ({ agent_url: URL_A, agent_card: card(more), result: [], status_code: 200 })

const onClose = vi.fn()
let client: QueryClient
let refreshed: () => unknown[]
const open = () => render(<QueryClientProvider client={client}><AddAgentDialog onClose={onClose} returnFocus={vi.fn()} /></QueryClientProvider>)
const address = () => screen.getByLabelText('Agent address')
const press = (name: string) => userEvent.click(screen.getByRole('button', { name }))
const check = async (url = URL_A) => {
  await userEvent.type(address(), `${url}{Enter}`)
}

beforeEach(() => {
  client = new QueryClient()
  const invalidate = vi.spyOn(client, 'invalidateQueries')
  refreshed = () => invalidate.mock.calls.map(([filters]) => filters?.queryKey?.[0]).sort()
  inspection.inspectAgentCard.mockResolvedValue(good())
  api.registerAgent.mockResolvedValue({ success: true, agent: { agent_id: 'new/1', name: 'Support Agent' } })
})
afterEach(() => {
  cleanup()
  vi.resetAllMocks()
})

describe('AddAgentDialog', () => {
  it('asks for a full address before it checks', async () => {
    open()
    expect(address()).toHaveAttribute('autocomplete', 'off')
    await check('agents.example.com')
    expect(screen.getByRole('alert')).toHaveTextContent('Enter the full address, starting with http:// or https://.')
    expect(inspection.inspectAgentCard).not.toHaveBeenCalled()
  })

  it('checks with one request, shows what it found and adds it', async () => {
    open()
    await check()
    expect(await screen.findByText('Agent found')).toBeInTheDocument()
    expect(screen.getByText('Support Agent')).toBeInTheDocument()
    expect(screen.getByText('Answers customers.')).toBeInTheDocument()
    expect(screen.getByText('Skills: Answer a customer, Open a ticket')).toBeInTheDocument()
    expect(inspection.inspectAgentCard).toHaveBeenCalledTimes(1)
    expect(inspection.inspectAgentCard).toHaveBeenCalledWith({ agent_url: URL_A })
    expect(inspection.inspectA2AConnection).not.toHaveBeenCalled()

    await press('Add agent')
    await waitFor(() => expect(nav.replace).toHaveBeenCalledWith('/agents/new%2F1'))
    expect(api.registerAgent).toHaveBeenCalledWith({ agent_url: URL_A })
    expect(refreshed()).toEqual(['agents', 'directory'])
    expect(toast.success).toHaveBeenCalledWith('Support Agent added.')
    expect(client.getMutationCache().getAll()).toEqual([])
    expect(JSON.stringify(client.getQueryCache().getAll().map(query => query.state)) + window.location.href).not.toContain('secret-path')
  })

  it('lists the problems of a card, and does not add it', async () => {
    inspection.inspectAgentCard.mockResolvedValue({ ...good(), result: ["Field 'skills' array is empty."], status_code: 422 })
    open()
    await check()
    expect(await screen.findByText("This agent's card has problems:")).toBeInTheDocument()
    expect(screen.getByText("Field 'skills' array is empty.")).toBeInTheDocument()
    expect(screen.queryByRole('button', { name: 'Add agent' })).toBeNull()
    inspection.inspectAgentCard.mockResolvedValue(good())
    await press('Check again')
    expect(await screen.findByRole('button', { name: 'Add agent' })).toBeInTheDocument()
  })

  it("shows the backend's reason when there is no card, and no text of a failed request", async () => {
    inspection.inspectAgentCard.mockResolvedValue({ agent_url: URL_A, result: ['Failed to connect to the agent.'], status_code: 502 })
    open()
    await check()
    expect(await screen.findByRole('alert')).toHaveTextContent('Failed to connect to the agent.')
    inspection.inspectAgentCard.mockRejectedValue(new Error(`HTTP error for ${URL_A}`))
    await press('Check address')
    await waitFor(() => expect(screen.getByRole('alert')).toHaveTextContent("Hybro couldn't check this address. Try again."))
    expect(document.body.textContent).not.toContain('secret-path')
  })

  it('drops the card, and an answer still on its way, when the address changes', async () => {
    open()
    await check()
    await screen.findByText('Agent found')
    await userEvent.type(address(), '2')
    expect(screen.queryByText('Agent found')).toBeNull()

    let answer!: (value: object) => void
    inspection.inspectAgentCard.mockImplementation(() => new Promise(resolve => { answer = resolve }))
    await press('Check address')
    await userEvent.type(address(), '3')
    await act(async () => answer(good({ name: 'Stale' })))
    expect(screen.queryByText('Stale')).toBeNull()
    expect(screen.getByRole('button', { name: 'Check address' })).toBeEnabled()
  })

  it.each([
    [200, [], 'The agent answered.', false],
    [422, ['Expected JSON'], 'The agent did not accept this message. You can still add it.', true],
    [500, ['Its own error'], 'The test failed.', true],
  ])('tests the connection only when asked: %i', async (status, result, text, hasLines) => {
    inspection.inspectA2AConnection.mockResolvedValue({ agent_url: URL_A, is_valid: false, result, status_code: status })
    open()
    await check()
    await press('Test connection')
    const message = screen.getByLabelText('Test message')
    expect(message).toHaveValue('Where is my parcel?')
    expect(message).toHaveAttribute('maxlength', '10000')
    await userEvent.clear(message)
    await userEvent.type(message, 'custom')
    await press('Send test message')
    expect(await screen.findByText(text)).toBeInTheDocument()
    expect(inspection.inspectA2AConnection).toHaveBeenCalledWith({ agent_url: URL_A, probe_text: 'custom' })
    if (hasLines) expect(screen.getByText(result[0])).toBeInTheDocument()
    expect(screen.getByRole('button', { name: 'Add agent' })).toBeEnabled()
  })

  it('starts the test with a plain message, and drops a late answer with its address', async () => {
    let answer!: (value: object) => void
    inspection.inspectAgentCard.mockResolvedValue(good({ skills: [] }))
    inspection.inspectA2AConnection.mockImplementation(() => new Promise(resolve => { answer = resolve }))
    open()
    await check()
    await press('Test connection')
    expect(screen.getByLabelText('Test message')).toHaveValue('Hello, how are you?')
    await press('Send test message')
    await userEvent.type(address(), '2{Enter}')
    await screen.findByText('Agent found')
    await act(async () => answer({ result: ['late'], status_code: 500 }))
    expect(screen.queryByText('late')).toBeNull()
  })

  it('says why Hybro refused it, but no other error text', async () => {
    api.registerAgent.mockRejectedValue(new ApiError(409, 'x', { detail: { code: 'c', message: 'This agent is already registered.' } }))
    open()
    await check()
    await screen.findByText('Agent found')
    await press('Add agent')
    expect(await screen.findByRole('alert')).toHaveTextContent('This agent is already registered.')
    for (const failure of [
      () => api.registerAgent.mockRejectedValue(new ApiError(500, `at ${URL_A}`)),
      () => api.registerAgent.mockResolvedValue({ success: false, error: `at ${URL_A}` }),
    ]) {
      failure()
      await press('Add agent')
      await waitFor(() => expect(screen.getByRole('alert')).toHaveTextContent("The agent couldn't be added. Try again."))
    }
    expect(nav.replace).not.toHaveBeenCalled()
    expect(document.body.textContent).not.toContain('secret-path')
  })

  it('adds and looks for local agents one after the other', async () => {
    let found!: (value: object) => void
    api.discoverLocalAgents.mockImplementation(() => new Promise(resolve => { found = resolve }))
    open()
    await check()
    await screen.findByText('Agent found')
    await press('Find local agents')
    await press('Add agent')
    expect(api.registerAgent).not.toHaveBeenCalled()
    await act(async () => found({ agents_found: 0, agents_added: 0, agents_reactivated: 0 }))
    api.registerAgent.mockImplementation(() => new Promise(() => {}))
    await press('Add agent')
    expect(api.registerAgent).toHaveBeenCalled()
    await press('Find local agents')
    expect(api.discoverLocalAgents).toHaveBeenCalledTimes(1)
  })

  it('keeps looking for local agents while the address changes', async () => {
    api.discoverLocalAgents.mockImplementation(() => new Promise(() => {}))
    open()
    await press('Find local agents')
    await userEvent.type(address(), 'https://b')
    await press('Find local agents')
    expect(api.discoverLocalAgents).toHaveBeenCalledTimes(1)
  })

  it('stays open while it adds', async () => {
    let done!: (value: object) => void
    api.registerAgent.mockImplementation(() => new Promise(resolve => { done = resolve }))
    open()
    await check()
    await screen.findByText('Agent found')
    await press('Add agent')
    await userEvent.keyboard('{Escape}')
    expect(onClose).not.toHaveBeenCalled()
    await act(async () => done({ success: false }))
    await userEvent.keyboard('{Escape}')
    expect(onClose).toHaveBeenCalled()
  })

  it.each([
    [{ agents_found: 3, agents_added: 1, agents_reactivated: 1 }, 'Added 2 local agents.', true],
    [{ agents_found: 3, agents_added: 1, agents_reactivated: 0 }, 'Added 1 local agent.', true],
    [{ agents_found: 3, agents_added: 0, agents_reactivated: 0 }, 'Hybro already has the 3 agents it found.', false],
    [{ agents_found: 1, agents_added: 0, agents_reactivated: 0 }, 'Hybro already has the agent it found.', false],
    [{ agents_found: 0, agents_added: 0, agents_reactivated: 0 }, 'No agents found on this computer.', false],
  ])('finds local agents: %o', async (result, text, closes) => {
    api.discoverLocalAgents.mockResolvedValue(result)
    open()
    await press('Find local agents')
    // A search also marks agents that stopped.
    await waitFor(() => expect(refreshed()).toEqual(['agents', 'directory']))
    if (closes) {
      expect(toast.success).toHaveBeenCalledWith(text)
      expect(onClose).toHaveBeenCalled()
    } else {
      expect(await screen.findByText(text)).toBeInTheDocument()
      expect(onClose).not.toHaveBeenCalled()
    }
  })

  it('says when it cannot look for local agents, and links the adapter', async () => {
    api.discoverLocalAgents.mockRejectedValue(new Error('x'))
    open()
    await press('Find local agents')
    expect(await screen.findByRole('alert')).toHaveTextContent("Hybro couldn't look for local agents. Finding them may be switched off in Settings.")
    expect(screen.getByRole('link', { name: 'a2a-adapter' })).toHaveAttribute('href', 'https://github.com/hybroai/a2a-adapter')
  })
})
