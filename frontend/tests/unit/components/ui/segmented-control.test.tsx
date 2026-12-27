import { afterEach, describe, expect, it, vi } from 'vitest'
import { cleanup, render, screen } from '@testing-library/react'
import userEvent from '@testing-library/user-event'
import { Network } from 'lucide-react'
import { SegmentedControl } from '@/components/ui/segmented-control'

const options = [{ value: 'list', label: 'List' }, { value: 'map', label: 'Map', icon: Network }] as const

afterEach(cleanup)

describe('SegmentedControl', () => {
  it('marks the active option and changes on click', async () => {
    const onValueChange = vi.fn()
    render(<SegmentedControl label="View" value="list" options={options} onValueChange={onValueChange} />)
    expect(screen.getByRole('radio', { name: 'List' })).toHaveAttribute('aria-checked', 'true')
    expect(screen.getByRole('radio', { name: 'List' })).toHaveClass('text-brand')
    expect(screen.getByRole('radio', { name: 'Map' })).not.toHaveClass('text-brand')
    expect(screen.getByRole('radio', { name: 'Map' }).querySelector('svg')).toHaveAttribute('aria-hidden', 'true')
    expect(screen.getByRole('radio', { name: 'List' }).querySelector('svg')).toBeNull()
    await userEvent.click(screen.getByRole('radio', { name: 'Map' }))
    expect(onValueChange).toHaveBeenCalledWith('map')
  })

  it('moves selection with arrow keys and keeps one tab stop', async () => {
    const onValueChange = vi.fn()
    render(<SegmentedControl label="View" value="list" options={options} onValueChange={onValueChange} />)
    expect(screen.getByRole('radio', { name: 'Map' })).toHaveAttribute('tabindex', '-1')
    screen.getByRole('radio', { name: 'List' }).focus()
    await userEvent.keyboard('{ArrowRight}')
    expect(onValueChange).toHaveBeenCalledWith('map')
  })
})
