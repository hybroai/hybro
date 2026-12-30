import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
import { cleanup, fireEvent, render, screen, waitFor, within } from '../../utils/test-utils'
import userEvent from '@testing-library/user-event'
import { stubFetchWithoutSignal } from '../../utils/fetch-without-signal'
import { BILLING, FINANCE, serveGroups, TRAVEL } from '../../utils/serve-groups'

vi.mock('@/lib/config', () => ({ publicConfig: () => ({ api_base_url: 'https://hybro.example', api_prefix: '/api/v1', inspection_timeout_ms: 30_000 }) }))
const auth = vi.hoisted(() => ({ userId: 'owner', user: { id: 'owner', firstName: 'Test' }, isLoaded: true, isSignedIn: true, getToken: async () => null }))
vi.mock('@/lib/auth', async original => ({ ...await original<typeof import('@/lib/auth')>(), useUser: () => auth, useAuth: () => auth }))
const createAndNavigate = vi.hoisted(() => vi.fn())
vi.mock('@/hooks/useChatRoomCreation', () => ({ useChatRoomCreation: () => ({ creating: false, createAndNavigate }) }))
vi.mock('@/hooks/useSetupStatus', () => ({ useSetupStatus: () => ({ data: undefined }) }))
vi.mock('next/navigation', () => ({
  usePathname: () => '/chat',
  useSearchParams: () => new URLSearchParams(),
  useRouter: () => ({ push: vi.fn() }),
}))
vi.mock('sonner', () => ({ toast: { success: vi.fn(), error: vi.fn() } }))

import { toast } from 'sonner'
import ChatPage from '@/app/(portal)/chat/page'
import { GROUP_PICKER_ID } from '@/components/group-selector'
import { useRoomUiStore } from '@/stores/room-ui-store'

const picker = () => document.getElementById(GROUP_PICKER_ID)!
const user = userEvent.setup({ pointerEventsCheck: 0 })

beforeEach(() => {
  vi.stubGlobal('ResizeObserver', class { observe() {} unobserve() {} disconnect() {} })
  createAndNavigate.mockReset().mockResolvedValue(true)
  vi.mocked(toast.error).mockClear()
  useRoomUiStore.setState({ pendingChatHandoff: null })
  stubFetchWithoutSignal()
})
afterEach(() => {
  cleanup()
  vi.unstubAllGlobals()
})

async function send() {
  const editor = document.querySelector<HTMLElement>('[contenteditable="true"]')!
  editor.textContent = 'Hello'
  fireEvent.input(editor)
  const before = createAndNavigate.mock.calls.length
  fireEvent.click(screen.getByLabelText('Send message'))
  await waitFor(() => expect(createAndNavigate).toHaveBeenCalledTimes(before + 1))
  return createAndNavigate.mock.lastCall![1]
}
async function pick(name: string) {
  await user.click(picker())
  await user.click(await screen.findByRole('menuitem', { name: new RegExp(`^${name}`) }))
}

describe('a chat that could not start', () => {
  it.each([
    ['the agent', 'Billing Agent', { selectedAgents: [BILLING], dispatch: { message_target_mode: 'room_default' } }],
    ['the group', 'Travel', { selectedAgents: undefined, dispatch: { message_target_mode: 'saved_group', target_group_id: 'g2' } }],
  ])('keeps the page with the text, the attachment and %s, and sends them again', async (kind, name, target) => {
    serveGroups()
    const revoke = vi.fn()
    vi.stubGlobal('URL', Object.assign(class extends URL {}, { createObjectURL: () => 'blob:draft', revokeObjectURL: revoke }))
    createAndNavigate.mockResolvedValueOnce(false)
    if (kind === 'the agent') useRoomUiStore.getState().setPendingChatHandoff({ draft: '', seedAgents: [BILLING] })
    const { container } = render(<ChatPage />)
    if (kind === 'the group') {
      await waitFor(() => expect(picker()).toBeInTheDocument())
      await pick(name)
    }
    await waitFor(() => expect(picker()).toHaveTextContent(name))
    const file = new File(['x'], 'plan.png', { type: 'image/png' })
    await user.upload(container.querySelector<HTMLInputElement>('input[type="file"]')!, file)

    const first = await send()
    expect(first).toMatchObject({ ...target, attachments: [{ file }] })
    const editor = container.querySelector('[contenteditable="true"]')
    await waitFor(() => expect(editor).toHaveTextContent('Hello'))
    expect(revoke).not.toHaveBeenCalled()
    expect(picker()).toHaveTextContent(name)
    // createAndNavigate shows the reason; the page adds no second message.
    expect(toast.error).not.toHaveBeenCalled()

    fireEvent.click(screen.getByLabelText('Send message'))
    await waitFor(() => expect(createAndNavigate).toHaveBeenCalledTimes(2))
    expect(createAndNavigate.mock.lastCall).toEqual(['Hello', first])
  })
})

describe('a chat with a group', () => {
  it('starts with the group of its page, also after another choice and back', async () => {
    serveGroups()
    useRoomUiStore.getState().setPendingChatHandoff({ draft: '', seedGroup: FINANCE })
    render(<ChatPage />)
    await waitFor(() => expect(picker()).toHaveTextContent('Finance'))
    expect(useRoomUiStore.getState().pendingChatHandoff).toBeNull()
    expect(await send()).toMatchObject({ selectedAgents: undefined, dispatch: { message_target_mode: 'saved_group', target_group_id: 'g 1' } })
    await pick('All agents')
    expect(picker()).toHaveTextContent('All agents')
    await pick('Finance')
    expect(picker()).toHaveTextContent('Finance')
    expect(await send()).toMatchObject({ dispatch: { message_target_mode: 'saved_group', target_group_id: 'g 1' } })
  })

  it('goes to all agents when the group is gone', async () => {
    serveGroups([TRAVEL])
    useRoomUiStore.getState().setPendingChatHandoff({ draft: '', seedGroup: FINANCE })
    render(<ChatPage />)
    await waitFor(() => expect(picker()).toHaveTextContent('All agents'))
  })

  it('uses a group made here instead of the agent the chat was opened for', async () => {
    serveGroups()
    useRoomUiStore.getState().setPendingChatHandoff({ draft: '', seedAgents: [BILLING] })
    render(<ChatPage />)
    await waitFor(() => expect(picker()).toHaveTextContent('Billing Agent'))
    await pick('Create group')
    const window = await screen.findByRole('dialog', { name: 'Create group' })
    await user.type(within(window).getByLabelText('Name'), 'Money')
    // The window reads the agents itself, offline ones too.
    await user.click(await within(window).findByRole('checkbox', { name: 'Docs Agent Offline' }))
    await user.click(within(window).getByRole('button', { name: 'Create group' }))
    await waitFor(() => expect(screen.queryByRole('dialog')).toBeNull())
    expect(picker()).toHaveTextContent('Money')
    expect(picker()).toHaveFocus()
    expect(await send()).toMatchObject({ dispatch: { message_target_mode: 'saved_group', target_group_id: 'new' }, selectedAgents: undefined })
  })

  it('finds a group whose answer got lost', async () => {
    const state = serveGroups()
    state.lost.add('POST')
    render(<ChatPage />)
    await waitFor(() => expect(picker()).toBeInTheDocument())
    await pick('Create group')
    const window = await screen.findByRole('dialog', { name: 'Create group' })
    await user.type(within(window).getByLabelText('Name'), 'Money')
    await user.click(await within(window).findByRole('checkbox', { name: 'Billing Agent' }))
    await user.click(within(window).getByRole('button', { name: 'Create group' }))
    expect(await within(window).findByRole('alert')).toHaveTextContent("The group couldn't be saved.")
    await user.click(within(window).getByRole('button', { name: 'Cancel' }))
    await waitFor(() => expect(screen.queryByRole('dialog')).toBeNull())
    await user.click(picker())
    expect(await screen.findByRole('menuitem', { name: /^Money/ })).toBeInTheDocument()
  })

  it.each([
    ['Edit', 'dialog', 'Edit group', 'Cancel'], ['Delete', 'alertdialog', 'Delete Finance?', 'Delete'],
  ])('%s gives the focus back to the picker', async (action, role, name, button) => {
    const state = serveGroups()
    render(<ChatPage />)
    await waitFor(() => expect(picker()).toBeInTheDocument())
    await user.click(picker())
    await user.click(await screen.findByTitle(`${action} Finance`))
    const window = await screen.findByRole(role, { name })
    await user.click(within(window).getByRole('button', { name: button }))
    await waitFor(() => expect(screen.queryByRole(role)).toBeNull())
    await waitFor(() => expect(picker()).toHaveFocus())
    if (action === 'Edit') return
    expect(state.sent).toEqual([['DELETE']])
    await user.click(picker())
    expect(await screen.findByRole('menuitem', { name: /^Travel/ })).toBeInTheDocument()
    expect(screen.queryByRole('menuitem', { name: /^Finance/ })).toBeNull()
  })
})
