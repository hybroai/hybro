import { afterEach, describe, expect, it } from 'vitest'
import { cleanup, render, screen } from '@testing-library/react'
import { Button } from '@/components/ui/button'

afterEach(cleanup)

describe('Button variants', () => {
  it('draws destructive as the main button, in red', () => {
    render(<Button variant="destructive">Delete</Button>)
    expect(screen.getByRole('button', { name: 'Delete' })).toHaveClass('bg-destructive-soft', 'text-status-error', 'hover:bg-destructive-soft/80')
  })

  it('fills secondary without a line around it', () => {
    render(<Button variant="secondary">Add agent</Button>)
    const button = screen.getByRole('button', { name: 'Add agent' })
    expect(button).toHaveClass('bg-secondary')
    expect(button.className).not.toMatch(/(^|\s)border(\s|-)/)
  })

  it('writes every button but the quiet and the red one in blue, the main one on soft blue', () => {
    render(<><Button>Save</Button><Button variant="secondary">Cancel</Button><Button variant="outline">Try</Button><Button variant="ghost">Back</Button><Button variant="destructive">Delete</Button></>)
    const button = (name: string) => screen.getByRole('button', { name })
    expect(button('Save')).toHaveClass('bg-brand-soft', 'text-brand')
    for (const name of ['Cancel', 'Try']) expect(button(name)).toHaveClass('text-brand')
    for (const name of ['Back', 'Delete']) expect(button(name)).not.toHaveClass('text-brand')
  })

  it('offers a 32px icon size', () => {
    render(<Button size="iconSm" aria-label="Close">x</Button>)
    expect(screen.getByRole('button', { name: 'Close' }).className).toContain('size-8')
  })
})

describe('A busy Button', () => {
  // It keeps the focus, so it is `aria-disabled` and not `disabled`, and must look the same.
  it('looks disabled', () => {
    render(<Button aria-disabled>Save</Button>)
    expect(screen.getByRole('button')).toHaveClass('aria-disabled:cursor-not-allowed', 'aria-disabled:opacity-50')
  })

  it('can take another opacity', () => {
    render(<Button aria-disabled className="aria-disabled:opacity-40">Next</Button>)
    expect(screen.getByRole('button')).toHaveClass('aria-disabled:opacity-40')
    expect(screen.getByRole('button')).not.toHaveClass('aria-disabled:opacity-50')
  })
})
