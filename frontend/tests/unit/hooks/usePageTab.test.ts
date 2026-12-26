import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
import { act, renderHook } from '@testing-library/react'
import { arrive, navigate } from '../../utils/navigation'

const nav = vi.hoisted(() => ({ query: '', replace: vi.fn() }))
vi.mock('next/navigation', () => ({ useSearchParams: () => new URLSearchParams(nav.query), usePathname: () => '/agents/a', useRouter: () => nav }))

import { usePageTab } from '@/hooks/usePageTab'

beforeEach(() => { nav.replace.mockReset().mockImplementation(navigate) })
afterEach(arrive)

describe('usePageTab', () => {
  it.each([['', 'overview'], ['tab=sessions', 'sessions'], ['tab=else', 'overview']])('reads "%s" as %s', (query, tab) => {
    nav.query = query
    expect(renderHook(() => usePageTab()).result.current[0]).toBe(tab)
  })

  it.each([['', 'sessions', '/agents/a?tab=sessions'], ['tab=sessions', 'overview', '/agents/a']])('from "%s" to %s goes to %s', (query, tab, address) => {
    nav.query = query
    const { result } = renderHook(() => usePageTab())
    act(() => result.current[1](tab))
    expect(nav.replace).toHaveBeenCalledWith(address, { scroll: false })
    expect(result.current[0]).toBe(tab)
  })
})
