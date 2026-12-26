import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
import { act, renderHook } from '@testing-library/react'
import { parseAgentListState, serializeAgentListState, type AgentListState } from '@/lib/agent-list-state'
import { arrive, navigate } from '../../utils/navigation'

const nav = vi.hoisted(() => ({ query: '', replace: vi.fn() }))
vi.mock('next/navigation', () => ({ useSearchParams: () => new URLSearchParams(nav.query), usePathname: () => '/agents', useRouter: () => nav }))

import { useUrlState } from '@/hooks/useUrlState'

const open = (query: string) => {
  nav.query = query
  const { result, rerender } = renderHook(() => useUrlState(parseAgentListState, serializeAgentListState))
  return {
    state: () => result.current[0],
    update: (patch: Partial<AgentListState>) => act(() => result.current[1](patch)),
    /** The router ends every navigation at `query`. */
    end: async (query: string) => {
      nav.query = query
      await arrive()
      rerender()
    },
  }
}
const wentTo = () => nav.replace.mock.lastCall?.[0]

beforeEach(() => { nav.replace.mockReset().mockImplementation(navigate) })
afterEach(arrive)

describe('useUrlState', () => {
  it('builds each change on the one before, which shows at once', async () => {
    const page = open('origin=local')
    page.update({ status: 'offline' })
    page.update({ q: 'a' })
    page.update({ q: 'ab' })
    expect(page.state()).toMatchObject({ q: 'ab', status: 'offline', origin: 'local' })
    expect(wentTo()).toBe('/agents?q=ab&status=offline&origin=local')
    await page.end('q=ab&status=offline&origin=local')
    page.update({ status: '' })
    expect(wentTo()).toBe('/agents?q=ab&origin=local')
  })

  it.each<[string, string, Partial<AgentListState>[]]>([
    ['changed nothing', 'status=offline', [{ q: '' }]],
    ['was taken back', 'q=a', [{ q: 'ab' }, { q: 'a' }]],
    ['never got there', '', [{ status: 'offline' }]],
  ])('forgets a change that %s once another link won', async (_, query, patches) => {
    const page = open(query)
    patches.forEach(page.update)
    await page.end('')
    page.update({ add: true })
    expect(wentTo()).toBe('/agents?add=1')
  })

  it('takes the same choice again after another link won', async () => {
    const page = open('')
    page.update({ status: 'offline' })
    await page.end('')
    expect(page.state().status).toBe('')
    nav.replace.mockClear()
    page.update({ status: 'offline' })
    expect(wentTo()).toBe('/agents?status=offline')
  })
})
