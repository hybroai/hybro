import { beforeEach, expect, it, vi } from 'vitest'
import { act, renderHook } from '@testing-library/react'
import { parseAgentListState, serializeAgentListState } from '@/lib/agent-list-state'

const nav = vi.hoisted(() => ({ query: '', replace: vi.fn() }))
vi.mock('next/navigation', () => ({ useSearchParams: () => new URLSearchParams(nav.query), usePathname: () => '/agents', useRouter: () => nav }))

import { useUrlState } from '@/hooks/useUrlState'

beforeEach(() => vi.clearAllMocks())

it('does not bring a filter back that has left the address', () => {
  nav.query = 'status=offline'
  const { result, rerender } = renderHook(() => useUrlState(parseAgentListState, serializeAgentListState))
  // Escape in an empty search box changes nothing.
  act(() => result.current[1]({ q: '' }))
  expect(nav.replace).not.toHaveBeenCalled()
  nav.query = ''
  rerender()
  act(() => result.current[1]({ add: true }))
  expect(nav.replace).toHaveBeenCalledWith('/agents?add=1', { scroll: false })
})
