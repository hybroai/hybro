import { afterEach, describe, expect, it, vi } from 'vitest'
import { cleanup, fireEvent, render, screen } from '@testing-library/react'
import { AttachmentPreview } from '@/components/attachment-preview'

const attachment = (id: string, name: string) => ({
  id, file: new File(['x'], name, { type: 'text/plain' }), previewUrl: null, status: 'pending' as const,
})

describe('AttachmentPreview', () => {
  afterEach(cleanup)

  it('names each remove button after its file', () => {
    const onRemove = vi.fn()
    render(<AttachmentPreview attachments={[attachment('a', 'notes.txt'), attachment('b', 'plan.txt')]} onRemove={onRemove} />)

    fireEvent.click(screen.getByRole('button', { name: 'Remove plan.txt' }))

    expect(screen.getByRole('button', { name: 'Remove notes.txt' })).toBeTruthy()
    expect(onRemove).toHaveBeenCalledExactlyOnceWith('b')
  })
})
