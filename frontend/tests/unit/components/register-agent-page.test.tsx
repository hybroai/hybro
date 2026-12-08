import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
import userEvent from '@testing-library/user-event'
import { cleanup, render, screen, waitFor } from '../../utils/test-utils'
import RegisterAgentPage from '@/app/(portal)/network/agents/new/page'
import type { AgentCardView } from '@/lib/types/agent'

const push = vi.fn()
vi.mock('next/navigation', () => ({ useRouter: () => ({ push }) }))
vi.mock('@/lib/auth', () => ({
  useUser: () => ({ user: { id: 'owner-1' }, isLoaded: true }),
}))
vi.mock('sonner', () => ({
  toast: {
    success: vi.fn(),
    warning: vi.fn(),
    error: vi.fn(),
  },
}))

const mockGetAgentCardFromUrl = vi.fn()
const mockRegisterAgent = vi.fn()
const mockInspectAgentCard = vi.fn()
const mockInspectA2AConnection = vi.fn()

vi.mock('@/lib/api/agent', () => ({
  getAgentCardFromUrl: (...args: unknown[]) => mockGetAgentCardFromUrl(...args),
  registerAgent: (...args: unknown[]) => mockRegisterAgent(...args),
  registrationConflictMessage: () => null,
}))

vi.mock('@/lib/api/inspection', () => ({
  inspectAgentCard: (...args: unknown[]) => mockInspectAgentCard(...args),
  inspectA2AConnection: (...args: unknown[]) => mockInspectA2AConnection(...args),
}))

function makeCard(overrides: Partial<AgentCardView> = {}): AgentCardView {
  return {
    name: 'cdc-gpu-agent',
    description: 'Deterministic GPU analyzer',
    version: '0.1.0',
    provider_organization: null,
    icon_url: null,
    documentation_url: null,
    skills: [
      {
        id: 'analyze_gpu',
        name: 'Analyze GPU',
        description: 'Inspect GPU telemetry',
        tags: ['gpu'],
        examples: ['{"bundle_id": "bnd_example", "domain": "gpu"}'],
      },
    ],
    capabilities: {
      streaming: false,
      push_notifications: false,
      state_transition_history: false,
      extensions: false,
    },
    default_input_modes: ['text'],
    default_output_modes: ['text'],
    ...overrides,
  }
}

beforeEach(() => {
  push.mockReset()
  mockGetAgentCardFromUrl.mockReset()
  mockRegisterAgent.mockReset()
  mockInspectAgentCard.mockReset()
  mockInspectA2AConnection.mockReset()
  Element.prototype.scrollIntoView = vi.fn()
})

afterEach(() => {
  cleanup()
})

describe('RegisterAgentPage', () => {
  it('validates only the agent card on load and lets the owner register without running a live probe', async () => {
    const user = userEvent.setup()
    mockGetAgentCardFromUrl.mockResolvedValue({ success: true, card: makeCard() })
    mockInspectAgentCard.mockResolvedValue({
      agent_url: 'http://127.0.0.1:7201',
      result: [],
      status_code: 200,
    })
    mockRegisterAgent.mockResolvedValue({ success: true })

    render(<RegisterAgentPage />)

    await user.type(screen.getByLabelText('Agent URL'), 'http://127.0.0.1:7201')
    await user.click(screen.getByRole('button', { name: 'Load agent' }))

    await waitFor(() => {
      expect(mockInspectAgentCard).toHaveBeenCalledWith({
        agent_url: 'http://127.0.0.1:7201',
      })
    })
    expect(mockInspectA2AConnection).not.toHaveBeenCalled()

    const probeInput = screen.getByLabelText('Test message') as HTMLInputElement
    expect(probeInput.value).toBe('{"bundle_id": "bnd_example", "domain": "gpu"}')

    const registerButton = await screen.findByRole('button', { name: 'Register agent' })
    await user.click(registerButton)

    await waitFor(() => {
      expect(mockRegisterAgent).toHaveBeenCalledWith({
        agent_url: 'http://127.0.0.1:7201',
      })
    })
    expect(mockInspectA2AConnection).not.toHaveBeenCalled()
  })

  it('sends edited probe_text when the owner runs the optional connection test and still allows registration on probe failure', async () => {
    const user = userEvent.setup()
    mockGetAgentCardFromUrl.mockResolvedValue({
      success: true,
      card: makeCard({
        skills: [
          {
            id: 'probe',
            name: 'Probe',
            description: 'Run probe',
            tags: [],
            examples: [],
          },
        ],
      }),
    })
    mockInspectAgentCard.mockResolvedValue({
      agent_url: 'http://127.0.0.1:7204',
      result: [],
      status_code: 200,
    })
    mockInspectA2AConnection.mockResolvedValue({
      agent_url: 'http://127.0.0.1:7204',
      is_valid: false,
      result: ['Agent returned JSON-RPC error -32603: Expected ActionRequest JSON'],
      status_code: 500,
    })

    render(<RegisterAgentPage />)

    await user.type(screen.getByLabelText('Agent URL'), 'http://127.0.0.1:7204')
    await user.click(screen.getByRole('button', { name: 'Load agent' }))

    const probeInput = (await screen.findByLabelText('Test message')) as HTMLInputElement
    expect(probeInput.value).toBe('Hello, how are you?')

    await user.clear(probeInput)
    await user.type(probeInput, 'custom probe payload')
    await user.click(screen.getByRole('button', { name: 'Test connection' }))

    await waitFor(() => {
      expect(mockInspectA2AConnection).toHaveBeenCalledWith({
        agent_url: 'http://127.0.0.1:7204',
        probe_text: 'custom probe payload',
      })
    })

    expect(
      await screen.findByText('Agent returned JSON-RPC error -32603: Expected ActionRequest JSON')
    ).toBeInTheDocument()
    expect(probeInput.value).toBe('custom probe payload')
    expect(screen.getByRole('button', { name: 'Register agent' })).toBeInTheDocument()
  })

  it('renders a 422 input rejection as a warning rather than Passed or All passed, while still allowing registration', async () => {
    const user = userEvent.setup()
    mockGetAgentCardFromUrl.mockResolvedValue({ success: true, card: makeCard() })
    mockInspectAgentCard.mockResolvedValue({
      agent_url: 'http://127.0.0.1:7201',
      result: [],
      status_code: 200,
    })
    mockInspectA2AConnection.mockResolvedValue({
      agent_url: 'http://127.0.0.1:7201',
      is_valid: false,
      result: [
        'Agent responded over A2A, but rejected the test message (JSON-RPC -32602): Expected JSON payload',
      ],
      status_code: 422,
    })

    render(<RegisterAgentPage />)

    await user.type(screen.getByLabelText('Agent URL'), 'http://127.0.0.1:7201')
    await user.click(screen.getByRole('button', { name: 'Load agent' }))
    await screen.findByRole('button', { name: 'Register agent' })

    await user.click(screen.getByRole('button', { name: 'Test connection' }))

    expect(
      await screen.findByText(
        'Agent responded over A2A, but rejected the test message (JSON-RPC -32602): Expected JSON payload'
      )
    ).toBeInTheDocument()
    expect(screen.getAllByText('Warning')).toHaveLength(2)
    expect(screen.queryByText('All passed')).not.toBeInTheDocument()
    expect(screen.getByRole('button', { name: 'Register agent' })).toBeInTheDocument()
  })

  it('keeps registration hidden when agent card validation finds errors', async () => {
    const user = userEvent.setup()
    mockGetAgentCardFromUrl.mockResolvedValue({ success: true, card: makeCard() })
    mockInspectAgentCard.mockResolvedValue({
      agent_url: 'http://127.0.0.1:7201',
      result: ["Field 'skills' array is empty. Agent must have at least one skill if it performs actions."],
      status_code: 422,
    })

    render(<RegisterAgentPage />)

    await user.type(screen.getByLabelText('Agent URL'), 'http://127.0.0.1:7201')
    await user.click(screen.getByRole('button', { name: 'Load agent' }))

    expect(
      await screen.findByText(
        "Field 'skills' array is empty. Agent must have at least one skill if it performs actions."
      )
    ).toBeInTheDocument()
    expect(screen.queryByRole('button', { name: 'Register agent' })).not.toBeInTheDocument()
  })

  it('clears the loaded card and hides Register when the Agent URL is edited after loading', async () => {
    const user = userEvent.setup()
    mockGetAgentCardFromUrl
      .mockResolvedValueOnce({ success: true, card: makeCard({ name: 'agent-a' }) })
      .mockResolvedValueOnce({ success: true, card: makeCard({ name: 'agent-b' }) })
    mockInspectAgentCard
      .mockResolvedValueOnce({
        agent_url: 'https://a.example',
        result: [],
        status_code: 200,
      })
      .mockResolvedValueOnce({
        agent_url: 'https://b.example',
        result: [],
        status_code: 200,
      })
    mockRegisterAgent.mockResolvedValue({ success: true })

    render(<RegisterAgentPage />)

    const urlInput = screen.getByLabelText('Agent URL')
    await user.type(urlInput, 'https://a.example')
    await user.click(screen.getByRole('button', { name: 'Load agent' }))

    expect(await screen.findByText('agent-a')).toBeInTheDocument()
    expect(await screen.findByRole('button', { name: 'Register agent' })).toBeInTheDocument()

    const refreshedUrlInput = screen.getByLabelText('Agent URL')
    await user.clear(refreshedUrlInput)
    await user.type(refreshedUrlInput, 'https://b.example')

    expect(screen.queryByText('agent-a')).not.toBeInTheDocument()
    expect(screen.queryByRole('button', { name: 'Register agent' })).not.toBeInTheDocument()
    expect(screen.getByRole('button', { name: 'Load agent' })).toBeInTheDocument()

    await user.click(screen.getByRole('button', { name: 'Load agent' }))
    expect(await screen.findByText('agent-b')).toBeInTheDocument()

    await user.click(await screen.findByRole('button', { name: 'Register agent' }))
    await waitFor(() => {
      expect(mockRegisterAgent).toHaveBeenCalledWith({
        agent_url: 'https://b.example',
      })
    })
  })

  it('caps the Test message input at 10,000 characters and does not auto-scroll past Inspection on card validation', async () => {
    const user = userEvent.setup()
    mockGetAgentCardFromUrl.mockResolvedValue({ success: true, card: makeCard() })
    mockInspectAgentCard.mockResolvedValue({
      agent_url: 'http://127.0.0.1:7201',
      result: [],
      status_code: 200,
    })

    render(<RegisterAgentPage />)

    await user.type(screen.getByLabelText('Agent URL'), 'http://127.0.0.1:7201')
    await user.click(screen.getByRole('button', { name: 'Load agent' }))

    await screen.findByRole('button', { name: 'Register agent' })
    const probeInput = screen.getByLabelText('Test message') as HTMLInputElement
    expect(probeInput.maxLength).toBe(10000)

    await new Promise((resolve) => setTimeout(resolve, 260))
    expect(Element.prototype.scrollIntoView).toHaveBeenCalledTimes(1)
  })

  it('resets in-flight inspection loading flags and ignores stale responses on URL edit or reload', async () => {
    const user = userEvent.setup()

    type ConnectionResult = {
      agent_url: string
      is_valid: boolean
      result: string[]
      status_code: number
    }
    let resolveFirstProbe!: (value: ConnectionResult) => void
    let resolveSecondProbe!: (value: ConnectionResult) => void

    mockGetAgentCardFromUrl
      .mockResolvedValueOnce({ success: true, card: makeCard({ name: 'agent-a' }) })
      .mockResolvedValueOnce({ success: true, card: makeCard({ name: 'agent-b' }) })
      .mockResolvedValueOnce({ success: true, card: makeCard({ name: 'agent-b-reloaded' }) })
    mockInspectAgentCard
      .mockResolvedValueOnce({ agent_url: 'https://a.example', result: [], status_code: 200 })
      .mockResolvedValueOnce({ agent_url: 'https://b.example', result: [], status_code: 200 })
      .mockResolvedValueOnce({ agent_url: 'https://b.example', result: [], status_code: 200 })
    mockInspectA2AConnection
      .mockImplementationOnce(
        () =>
          new Promise<ConnectionResult>((resolve) => {
            resolveFirstProbe = resolve
          })
      )
      .mockImplementationOnce(
        () =>
          new Promise<ConnectionResult>((resolve) => {
            resolveSecondProbe = resolve
          })
      )
      .mockResolvedValueOnce({
        agent_url: 'https://b.example',
        is_valid: true,
        result: ['fresh probe ok'],
        status_code: 200,
      })

    render(<RegisterAgentPage />)

    await user.type(screen.getByLabelText('Agent URL'), 'https://a.example')
    await user.click(screen.getByRole('button', { name: 'Load agent' }))
    await screen.findByRole('button', { name: 'Register agent' })

    // Start connection probe on agent-a and leave it in flight.
    await user.click(screen.getByRole('button', { name: 'Test connection' }))
    expect(screen.getByLabelText('Test message')).toBeDisabled()

    // 1) Edit the URL while the probe is still in flight, then load agent-b.
    const editedUrlInput = screen.getByLabelText('Agent URL')
    await user.clear(editedUrlInput)
    await user.type(editedUrlInput, 'https://b.example')
    await user.click(screen.getByRole('button', { name: 'Load agent' }))

    expect(await screen.findByText('agent-b')).toBeInTheDocument()
    await screen.findByRole('button', { name: 'Register agent' })
    expect(screen.getByLabelText('Test message')).not.toBeDisabled()
    expect(screen.getByRole('button', { name: 'Test connection' })).not.toBeDisabled()

    // Late completion from agent-a's stale probe must be ignored.
    resolveFirstProbe({
      agent_url: 'https://a.example',
      is_valid: false,
      result: ['stale-probe-from-agent-a'],
      status_code: 500,
    })
    await new Promise((resolve) => setTimeout(resolve, 30))
    expect(screen.queryByText('stale-probe-from-agent-a')).not.toBeInTheDocument()

    // 2) Start another probe on agent-b, then click Reload agent while in flight.
    await user.click(screen.getByRole('button', { name: 'Test connection' }))
    expect(screen.getByLabelText('Test message')).toBeDisabled()

    await user.click(screen.getByRole('button', { name: 'Reload agent' }))
    expect(await screen.findByText('agent-b-reloaded')).toBeInTheDocument()
    await screen.findByRole('button', { name: 'Register agent' })
    expect(screen.getByLabelText('Test message')).not.toBeDisabled()

    resolveSecondProbe({
      agent_url: 'https://b.example',
      is_valid: false,
      result: ['stale-probe-before-reload'],
      status_code: 500,
    })
    await new Promise((resolve) => setTimeout(resolve, 30))
    expect(screen.queryByText('stale-probe-before-reload')).not.toBeInTheDocument()

    // Controls remain usable for a fresh probe after reload.
    await user.click(screen.getByRole('button', { name: 'Test connection' }))
    expect(await screen.findByText('fresh probe ok')).toBeInTheDocument()
  })
})
