import { describe, expect, it, vi } from 'vitest'

const redirect = vi.hoisted(() => vi.fn())
vi.mock('next/navigation', () => ({ redirect }))

import RulesPage from '@/app/(portal)/rules/page'

describe('the old address of the permissions', () => {
  it.each<[Record<string, string | string[]>, string]>([
    [{}, '/permissions'],
    [{ add: '' }, '/permissions?add='],
    [{ add: 'a&b', x: ['1', '2'] }, '/permissions?add=a%26b&x=1&x=2'],
  ])('goes from %o to %s', async (query, to) => {
    redirect.mockClear()
    await RulesPage({ searchParams: Promise.resolve(query) })
    expect(redirect.mock.calls).toEqual([[to]])
  })
})
