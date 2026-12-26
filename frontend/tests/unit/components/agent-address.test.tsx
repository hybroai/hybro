import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
import { QueryClient, QueryClientProvider } from '@tanstack/react-query'
import { act, cleanup, render, screen, waitFor } from '@testing-library/react'
import userEvent from '@testing-library/user-event'

const api = vi.hoisted(() => ({ getAgentAddress: vi.fn() }))
vi.mock('@/lib/api/agent', () => api)
vi.mock('sonner', () => ({ toast: { success: vi.fn(), error: vi.fn() } }))

import { toast } from 'sonner'
import { AgentAddress } from '@/components/agents/agent-address'

const SECRET = 'https://agents.example.com/secret-path'
const client = new QueryClient()
const show = (id = 'a') => <QueryClientProvider client={client}><AgentAddress agentId={id} /></QueryClientProvider>
const button = (name: string) => screen.getByRole('button', { name })
/** Whether the address stands anywhere it could be read later. */
const kept = () => JSON.stringify([
  document.documentElement.outerHTML, window.location.href, { ...window.localStorage }, { ...window.sessionStorage },
  client.getQueryCache().getAll().map(query => [query.queryKey, query.state]),
  client.getMutationCache().getAll().map(mutation => mutation.state),
]).includes('secret-path')

const write = vi.fn()
beforeEach(() => {
  api.getAgentAddress.mockResolvedValue({ address: SECRET })
  write.mockReset().mockResolvedValue(undefined)
  vi.stubGlobal('ClipboardItem', class { constructor(readonly items: Record<string, Promise<Blob>>) {} })
})
afterEach(() => {
  cleanup()
  vi.clearAllMocks()
  vi.unstubAllGlobals()
})

describe('AgentAddress', () => {
  it('reads nothing until asked, and forgets the address when hidden', async () => {
    const user = userEvent.setup()
    render(show())
    expect(api.getAgentAddress).not.toHaveBeenCalled()
    await user.click(button('Show address'))
    expect(await screen.findByText(SECRET)).toBeInTheDocument()
    expect(api.getAgentAddress).toHaveBeenCalledWith('a', expect.any(AbortSignal))

    await user.click(button('Hide address'))
    expect(kept()).toBe(false)
    await user.click(button('Show address'))
    expect(await screen.findByText(SECRET)).toBeInTheDocument()
    expect(api.getAgentAddress).toHaveBeenCalledTimes(2)
  })

  it('drops it for another agent and when it goes away', async () => {
    const user = userEvent.setup()
    const { rerender, unmount } = render(show())
    await user.click(button('Show address'))
    await screen.findByText(SECRET)
    rerender(show('b'))
    expect(kept()).toBe(false)
    expect(button('Show address')).toBeInTheDocument()
    await user.click(button('Show address'))
    await screen.findByText(SECRET)
    unmount()
    expect(kept()).toBe(false)
  })

  it('stops a read that is still on its way', async () => {
    let answer!: (value: { address: string }) => void
    api.getAgentAddress.mockImplementation(() => new Promise(resolve => { answer = resolve }))
    const { rerender } = render(show())
    await userEvent.click(button('Show address'))
    const signal = api.getAgentAddress.mock.lastCall![1] as AbortSignal
    rerender(show('b'))
    expect(signal.aborted).toBe(true)
    await act(async () => answer({ address: SECRET }))
    expect(kept()).toBe(false)
  })

  it('says that it could not load, without the error', async () => {
    api.getAgentAddress.mockRejectedValue(new Error(`no route to ${SECRET}`))
    render(show())
    await userEvent.click(button('Show address'))
    expect(await screen.findByRole('alert')).toHaveTextContent("The address couldn't load. Try again.")
    expect(kept()).toBe(false)
  })

  it('copies without showing it, with a read inside the click', async () => {
    const user = userEvent.setup()
    vi.spyOn(navigator, 'clipboard', 'get').mockReturnValue({ write } as unknown as Clipboard)
    render(show())
    await user.click(button('Copy address'))
    // The write starts at once, with the read as a promise: Safari forgets the click after a wait.
    expect(write).toHaveBeenCalledTimes(1)
    const [[item]] = write.mock.lastCall as [[{ items: Record<string, Promise<Blob>> }]]
    const blob = await item.items['text/plain']
    expect(blob.type).toBe('text/plain')
    expect(blob.size).toBe(SECRET.length)
    await waitFor(() => expect(toast.success).toHaveBeenCalledWith('Copied'))
    expect(kept()).toBe(false)
  })

  it('reads nothing to copy where there is no clipboard', async () => {
    const user = userEvent.setup()
    vi.spyOn(navigator, 'clipboard', 'get').mockReturnValue(undefined as unknown as Clipboard)
    render(show())
    await user.click(button('Copy address'))
    await waitFor(() => expect(toast.error).toHaveBeenCalledWith("Couldn't copy"))
    expect(api.getAgentAddress).not.toHaveBeenCalled()
  })
})
