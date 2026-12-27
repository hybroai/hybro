import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
import { HttpResponse } from 'msw'
import { focusManager, QueryClient, QueryClientProvider } from '@tanstack/react-query'
import { act, cleanup, render, screen, waitFor } from '@testing-library/react'
import { AgentRule, AgentRuleValue } from '@/components/agents/agent-rule'
import type { RuleView } from '@/lib/api/rules'
import { stubFetchWithoutSignal } from '../../utils/fetch-without-signal'
import { rule, serveRules } from '../../utils/serve-rules'

let client: QueryClient
let state: ReturnType<typeof serveRules>
const open = (rules: RuleView[]) => {
  state = serveRules(rules)
  return render(<QueryClientProvider client={client}><AgentRule agentId="a" /><div data-testid="pane"><AgentRuleValue agentId="a" /></div></QueryClientProvider>)
}
beforeEach(() => {
  // The app's own defaults, which would leave an older rule there.
  client = new QueryClient({ defaultOptions: { queries: { staleTime: 30_000, refetchOnWindowFocus: false } } })
  stubFetchWithoutSignal()
})
afterEach(() => {
  cleanup()
  client.clear()
  focusManager.setFocused(undefined)
  vi.unstubAllGlobals()
})

const section = () => screen.getByRole('region', { name: 'Permission' })
const pane = () => screen.getByTestId('pane')

describe('the rule of an agent', () => {
  it.each<[string, RuleView[], string, [string, string], string]>([
    ['its rule applies', [rule('1', 'a', 'ask'), rule('2', null, 'deny')], 'Hybro asks you before each message.', ['Change in Permissions', '/permissions'], 'Asks you first'],
    ['its rule is off', [rule('1', 'a', 'deny', false)], 'Its permission is off. Hybro lets every message through, as for every other agent.', ['Change in Permissions', '/permissions'], 'Allows every message'],
    ['its rule never applies', [rule('2', null, 'deny'), rule('1', 'a', 'allow')], 'Its permission never applies. Hybro denies every message, as for every other agent.', ['Change in Permissions', '/permissions'], 'Denies every message'],
    ['it has no rule', [rule('2', null, 'ask')], 'It has no permission of its own. Hybro asks you before each message, as for every other agent.', ['Add a permission', '/permissions?add=a'], 'Asks you first'],
  ])('when %s', async (_what, rules, text, [link, href], short) => {
    open(rules)
    expect(screen.getAllByRole('status', { name: 'Loading the permission' })).toHaveLength(2)
    expect(await screen.findByText(text)).toBeInTheDocument()
    expect(screen.getByRole('link', { name: link })).toHaveAttribute('href', href)
    expect(screen.getByRole('link', { name: short })).toHaveAttribute('href', '/permissions')
  })

  it('reads again when it is opened again, and when the owner comes back to the window', async () => {
    const { unmount } = open([rule('1', 'a', 'ask')])
    await screen.findByText('Hybro asks you before each message.')
    unmount()
    state.rules = [rule('1', 'a', 'allow')]
    render(<QueryClientProvider client={client}><AgentRule agentId="a" /></QueryClientProvider>)
    expect(await screen.findByText('Hybro lets every message through.')).toBeInTheDocument()
    state.rules = [rule('1', 'a', 'deny')]
    await act(async () => { focusManager.setFocused(false); focusManager.setFocused(true) })
    expect(await screen.findByText('Hybro denies every message.')).toBeInTheDocument()
  })

  it('never reads as "through" when the rules could not load, not even from an older read', async () => {
    open([rule('1', 'a', 'allow')])
    await screen.findByText('Hybro lets every message through.')
    state.before = () => HttpResponse.json({}, { status: 500 })
    await act(async () => { focusManager.setFocused(false); focusManager.setFocused(true) })
    expect(await screen.findByText("The permission couldn't load.")).toBeInTheDocument()
    expect(pane()).toHaveTextContent("Couldn't load")
    expect(section()).not.toHaveTextContent('through')
    expect(screen.queryByRole('link')).toBeNull()
    state.before = undefined
    await act(async () => screen.getByRole('button', { name: 'Retry' }).click())
    await waitFor(() => expect(section()).toHaveTextContent('Hybro lets every message through.'))
  })
})
