import { screen } from '@testing-library/react'

/** What the open menu shows from top to bottom, with "-" for the line between two items. */
export function menuLines(): (string | null)[] {
  return Array.from(screen.getByRole('menu').querySelectorAll('[role=menuitem], [role=separator]'))
    .map(line => line.getAttribute('role') === 'separator' ? '-' : line.textContent)
}
