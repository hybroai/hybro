import { describe, expect, it, vi } from 'vitest'

const redirect = vi.hoisted(() => vi.fn())
vi.mock('next/navigation', () => ({ redirect }))

import NetworkPage from '@/app/(portal)/network/page'

describe('the old address of the network', () => {
  it.each<[Record<string, string | string[]>, string]>([
    [{}, '/groups?view=map'],
    [{ view: 'structure', q: 'x', scope: 'subnet:g1', layout: 'subnet' }, '/groups?view=map'],
    [{ select: 'subnet:g/1', view: 'structure' }, '/groups/g%2F1'],
    [{ select: 'agent:a:1' }, '/agents/a%3A1'],
    [{ select: '' }, '/groups?view=map'],
    [{ select: 'agent:' }, '/groups?view=map'],
    [{ select: 'other:1' }, '/groups?view=map'],
    [{ select: ['agent:a', 'agent:b'] }, '/groups?view=map'],
  ])('goes from %o to %s', async (query, to) => {
    redirect.mockClear()
    await NetworkPage({ searchParams: Promise.resolve(query) })
    expect(redirect.mock.calls).toEqual([[to]])
  })
})
