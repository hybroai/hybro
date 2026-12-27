import { startTransition } from 'react'
import { act } from '@testing-library/react'

const underway: (() => void)[] = []

/** For a mocked `router.replace`: the navigation is on its way until `arrive`, as Next holds the transition it runs in. */
export function navigate(): void {
  startTransition(() => new Promise<void>(resolve => { underway.push(resolve) }))
}

/** Every navigation so far has ended. */
export async function arrive(): Promise<void> {
  await act(async () => { underway.splice(0).forEach(resolve => resolve()) })
}
