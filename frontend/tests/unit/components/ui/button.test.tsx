import { afterEach, describe, expect, it } from 'vitest'
import { cleanup, render, screen } from '@testing-library/react'
import { Button } from '@/components/ui/button'

afterEach(cleanup)

describe('Button variants', () => {
  it('fills destructive with red under white text', () => {
    render(<Button variant="destructive">Delete</Button>)
    expect(screen.getByRole('button', { name: 'Delete' })).toHaveClass('bg-destructive', 'text-destructive-foreground')
  })

  it('fills secondary without a line around it', () => {
    render(<Button variant="secondary">Add agent</Button>)
    const button = screen.getByRole('button', { name: 'Add agent' })
    expect(button).toHaveClass('bg-secondary')
    expect(button.className).not.toMatch(/(^|\s)border(\s|-)/)
  })

  it('offers a 32px icon size', () => {
    render(<Button size="iconSm" aria-label="Close">x</Button>)
    expect(screen.getByRole('button', { name: 'Close' }).className).toContain('size-8')
  })
})
