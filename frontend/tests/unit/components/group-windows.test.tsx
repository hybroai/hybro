import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
import { focusManager, onlineManager } from '@tanstack/react-query'
import { act, cleanup, render, screen, waitFor } from '../../utils/test-utils'
import userEvent from '@testing-library/user-event'
import { stubFetchWithoutSignal } from '../../utils/fetch-without-signal'
import { EMPTY, FINANCE, serveGroups, TRAVEL } from '../../utils/serve-groups'
import type { AgentGroup } from '@/lib/types/agent-group'

vi.mock('@/lib/config', () => ({ publicConfig: () => ({ api_base_url: 'https://hybro.example', api_prefix: '/api/v1', inspection_timeout_ms: 30_000 }) }))
const auth = vi.hoisted(() => ({ userId: 'owner', user: { id: 'owner' }, isLoaded: true, isSignedIn: true, getToken: async () => null }))
vi.mock('@/lib/auth', async original => ({ ...await original<typeof import('@/lib/auth')>(), useUser: () => auth, useAuth: () => auth }))
vi.mock('sonner', () => ({ toast: { success: vi.fn(), error: vi.fn() } }))

import { toast } from 'sonner'
import { DeleteGroupWindow, GroupWindow } from '@/components/groups/group-windows'

const done = vi.fn()
const close = vi.fn()
const back = vi.fn()

beforeEach(() => {
  // Radix Checkbox measures itself, which jsdom cannot.
  vi.stubGlobal('ResizeObserver', class { observe() {} unobserve() {} disconnect() {} })
  stubFetchWithoutSignal()
})
afterEach(() => {
  cleanup()
  onlineManager.setOnline(true)
  focusManager.setFocused(undefined)
  vi.clearAllMocks()
  vi.unstubAllGlobals()
})

const box = (name: string) => screen.findByRole('checkbox', { name })
const field = (name: string) => screen.getByLabelText<HTMLInputElement>(name)
const save = (name = 'Save') => userEvent.click(screen.getByRole('button', { name }))
async function edit(group: AgentGroup) {
  render(<GroupWindow group={group} onSaved={done} onClose={close} returnFocus={back} />)
  await screen.findAllByRole('checkbox')
}
async function create() {
  render(<GroupWindow onSaved={done} onClose={close} returnFocus={back} />)
  await screen.findAllByRole('checkbox')
}
const rename = async (name: string) => {
  await userEvent.clear(field('Name'))
  if (name) await userEvent.type(field('Name'), name)
}

describe('creating a group', () => {
  it('takes a name, a description and agents', async () => {
    const state = serveGroups([])
    await create()
    expect(screen.getByRole('dialog', { name: 'Create group' })).toBeInTheDocument()
    expect(field('Name')).toHaveFocus()
    expect(field('Name')).toHaveAttribute('placeholder', 'Engineering')
    expect(field('Name')).toHaveAttribute('maxlength', '120')
    expect(field('Description (optional)')).toHaveAccessibleDescription('Clients see it when they look for a group.')
    // By name, with the state of those that cannot answer.
    expect(screen.getAllByRole('checkbox').map(item => item.closest('label')!.textContent)).toEqual(['Billing Agent', 'Docs Agent Offline', 'Weather Agent Needs model provider'])
    await userEvent.type(field('Name'), ' Money ')
    await userEvent.type(field('Description (optional)'), 'For invoices. ')
    await userEvent.click(await box('Weather Agent Needs model provider'))
    await userEvent.click(await box('Billing Agent'))
    await save('Create group')
    await waitFor(() => expect(done).toHaveBeenCalledWith(expect.objectContaining({ group_id: 'new', name: 'Money' })))
    expect(state.sent).toEqual([['POST', { owner_id: 'owner', name: 'Money', description: 'For invoices.', agents: ['w', 'b/1'] }]])
    expect(toast.success).toHaveBeenCalledWith('Group created.')
  })

  it('asks for a name and an agent when saving, at the first of them', async () => {
    const state = serveGroups([])
    await create()
    expect(screen.queryByText('Enter a name.')).toBeNull()
    await save('Create group')
    expect(field('Name')).toHaveFocus()
    expect(field('Name')).toHaveAccessibleDescription('Enter a name.')
    expect(field('Name')).toBeInvalid()
    expect(screen.getByText('Choose at least one agent.')).toBeInTheDocument()
    await userEvent.type(field('Name'), 'Money')
    expect(screen.queryByText('Enter a name.')).toBeNull()
    await save('Create group')
    expect(await box('Billing Agent')).toHaveFocus()
    expect(screen.getByRole('group', { name: 'Agents' })).toHaveAccessibleDescription('Choose at least one agent.')
    expect(state.sent).toEqual([])
  })

  it('cannot make a second group, nor close, from the request until the window is gone', async () => {
    const state = serveGroups([])
    let answer = () => {}
    state.wait = new Promise(resolve => { answer = resolve })
    await create()
    await userEvent.type(field('Name'), 'Money')
    await userEvent.click(await box('Billing Agent'))
    await userEvent.dblClick(screen.getByRole('button', { name: 'Create group' }))
    await waitFor(() => expect(state.sent).toHaveLength(1))
    const press = async () => {
      await save('Create group')
      await userEvent.type(field('Name'), 'x{Enter}{Escape}')
      await userEvent.click(await box('Billing Agent'))
      for (const name of ['Cancel', 'Close']) await userEvent.click(screen.getByRole('button', { name }))
      expect(field('Name')).toHaveValue('Money')
      expect(await box('Billing Agent')).toBeChecked()
      expect(close).not.toHaveBeenCalled()
    }
    await press()
    answer()
    await waitFor(() => expect(done).toHaveBeenCalledTimes(1))
    await press()
    expect(state.sent).toHaveLength(1)
  })

  it('sends it also when the browser reports no network', async () => {
    onlineManager.setOnline(false)
    serveGroups([])
    await create()
    await userEvent.type(field('Name'), 'Money')
    await userEvent.click(await box('Billing Agent'))
    await save('Create group')
    await waitFor(() => expect(done).toHaveBeenCalled())
  })

  it('still shows a chosen agent that is removed in between', async () => {
    const state = serveGroups([])
    await create()
    await userEvent.click(await box('Billing Agent'))
    state.agents = state.agents.filter(({ agent_id: id }) => id !== 'b/1')
    act(() => { focusManager.setFocused(false) })
    act(() => { focusManager.setFocused(true) })
    const removed = await box('Removed agent b/1')
    expect(removed).toBeChecked()
    await userEvent.click(removed)
    await userEvent.type(field('Name'), 'Money')
    await save('Create group')
    expect(screen.getByText('Choose at least one agent.')).toBeInTheDocument()
    expect(state.sent).toEqual([])
  })

  it('says when there is no agent to choose', async () => {
    serveGroups([], [])
    render(<GroupWindow onSaved={done} onClose={close} returnFocus={back} />)
    expect(await screen.findByText('No agents yet. Add one on the Agents page first.')).toBeInTheDocument()
  })

  it('stays open with its text when it fails', async () => {
    serveGroups([]).failing.add('POST')
    await create()
    await userEvent.type(field('Name'), 'Money')
    await userEvent.click(await box('Billing Agent'))
    await save('Create group')
    expect(await screen.findByText("The group couldn't be saved. Try again.")).toBeInTheDocument()
    expect(document.body.textContent).not.toContain('secret')
    expect(field('Name')).toHaveValue('Money')
    expect(done).not.toHaveBeenCalled()
    await userEvent.click(screen.getByRole('button', { name: 'Cancel' }))
    expect(close).toHaveBeenCalled()
  })

  it('saves nothing without the agents, which it can read again', async () => {
    const state = serveGroups([])
    state.failing.add('agents')
    render(<GroupWindow onSaved={done} onClose={close} returnFocus={back} />)
    expect(screen.getByRole('status', { name: 'Loading agents' })).toBeInTheDocument()
    expect(await screen.findByText("The agents couldn't load.")).toBeInTheDocument()
    await userEvent.type(field('Name'), 'Money')
    expect(screen.getByRole('button', { name: 'Create group' })).toHaveAttribute('aria-disabled', 'true')
    state.failing.clear()
    await userEvent.click(screen.getByRole('button', { name: 'Retry' }))
    await box('Billing Agent')
    expect(field('Name')).toHaveValue('Money')
  })
})

describe('a page that was left while Hybro answers', () => {
  it.each([
    ['a save', 'POST', () => <GroupWindow onSaved={done} onClose={close} returnFocus={back} />, 'Group created.'],
    ['a delete', 'DELETE', () => <DeleteGroupWindow group={FINANCE} onDeleted={done} onClose={close} returnFocus={back} />, 'Group deleted.'],
  ])('is not changed by %s, which is still told', async (_name, method, window, told) => {
    const state = serveGroups()
    let answer = () => {}
    state.wait = new Promise<void>(resolve => { answer = resolve })
    const { unmount } = render(window())
    if (method === 'POST') {
      await userEvent.click(await box('Billing Agent'))
      await userEvent.type(field('Name'), 'Money')
    }
    await save(method === 'POST' ? 'Create group' : 'Delete')
    await waitFor(() => expect(state.sent).toHaveLength(1))
    unmount()
    answer()
    await waitFor(() => expect(toast.success).toHaveBeenCalledWith(told))
    expect(done).not.toHaveBeenCalled()
  })
})

describe('editing a group', () => {
  it('sends only what changed', async () => {
    const state = serveGroups()
    await edit(FINANCE)
    expect(screen.getByRole('dialog', { name: 'Edit group' })).toBeInTheDocument()
    await rename('Money')
    await save()
    await waitFor(() => expect(done).toHaveBeenCalledWith(expect.objectContaining({ name: 'Money' })))
    expect(state.sent).toEqual([['PUT', { name: 'Money' }]])
    expect(toast.success).toHaveBeenCalledWith('Group saved.')
  })

  it('closes without a request when nothing changed', async () => {
    const state = serveGroups()
    await edit(TRAVEL)
    // The mark of the use case is not in the field, and that is no change.
    expect(field('Description (optional)')).toHaveValue('Preset team for the “Travel Planner” use case.')
    await rename(' Travel ')
    await userEvent.click(await box('Billing Agent'))
    await userEvent.click(await box('Billing Agent'))
    await save()
    expect(close).toHaveBeenCalled()
    expect(state.sent).toEqual([])
    expect(toast.success).not.toHaveBeenCalled()
  })

  it('saves a changed description without the mark', async () => {
    const state = serveGroups()
    await edit(TRAVEL)
    await userEvent.type(field('Description (optional)'), ' Mine.')
    await save()
    await waitFor(() => expect(state.sent).toEqual([['PUT', { description: 'Preset team for the “Travel Planner” use case. Mine.' }]]))
  })

  it('keeps removed agents, last and with their ids, until they are unchecked', async () => {
    const state = serveGroups()
    await edit(FINANCE)
    expect(screen.getAllByRole('checkbox').map(item => [item.closest('label')!.textContent, item.getAttribute('aria-checked')])).toEqual([
      ['Billing Agent', 'true'], ['Docs Agent Offline', 'false'], ['Weather Agent Needs model provider', 'true'], ['Removed agent gone', 'true'],
    ])
    await userEvent.click(await box('Docs Agent Offline'))
    await save()
    await waitFor(() => expect(state.sent).toEqual([['PUT', { agents: ['w', 'gone', 'b/1', 'd'] }]]))
    cleanup()
    state.sent = []
    await edit(FINANCE)
    await userEvent.click(await box('Removed agent gone'))
    expect(await box('Removed agent gone')).not.toBeChecked()
    await save()
    await waitFor(() => expect(state.sent).toEqual([['PUT', { agents: ['w', 'b/1'] }]]))
  })

  it('renames a group without agents, and takes no last agent out', async () => {
    const state = serveGroups()
    await edit(EMPTY)
    await rename('Later')
    await save()
    await waitFor(() => expect(state.sent).toEqual([['PUT', { name: 'Later' }]]))
    cleanup()
    await edit(TRAVEL)
    await userEvent.click(await box('Weather Agent Needs model provider'))
    await save()
    expect(screen.getByText('Choose at least one agent.')).toBeInTheDocument()
    expect(state.sent).toHaveLength(1)
  })

  it('counts as saved when only the answer got lost', async () => {
    serveGroups().lost.add('PUT')
    await edit(FINANCE)
    await rename('Money')
    await save()
    await waitFor(() => expect(done).toHaveBeenCalledWith(expect.objectContaining({ name: 'Money' })))
  })
})

describe('deleting a group', () => {
  const ask = () => render(<DeleteGroupWindow group={FINANCE} onDeleted={done} onClose={close} returnFocus={back} />)

  it('asks, and also counts a group that is gone as deleted', async () => {
    // The route sends its 404 with HTTP 200.
    serveGroups([])
    ask()
    expect(screen.getByRole('button', { name: 'Cancel' })).toHaveFocus()
    await save('Delete')
    await waitFor(() => expect(done).toHaveBeenCalledTimes(1))
    expect(toast.success).toHaveBeenCalledWith('Group deleted.')
  })

  it('says when it failed', async () => {
    serveGroups().failing.add('DELETE')
    ask()
    await save('Delete')
    expect(await screen.findByText("The group couldn't be deleted. Try again.")).toBeInTheDocument()
    expect(done).not.toHaveBeenCalled()
  })
})
