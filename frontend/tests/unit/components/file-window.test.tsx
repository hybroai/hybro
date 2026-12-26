import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
import { cleanup, fireEvent, render, screen, waitFor, within } from '../../utils/test-utils'
import { toast } from 'sonner'

const files = vi.hoisted(() => ({ fetchRoomFileBlob: vi.fn() }))
vi.mock('@/lib/api/files', () => files)
const auth = { getToken: async () => null, userId: 'owner' }
vi.mock('@/lib/auth', () => ({ useAuth: () => auth }))
vi.mock('sonner', () => ({ toast: { error: vi.fn(), success: vi.fn() } }))

import { FileWindow } from '@/components/sessions/file-window'

const downloads: string[] = []
let id = 0

beforeEach(() => {
  downloads.length = 0
  files.fetchRoomFileBlob.mockReset().mockResolvedValue(new Blob(['<b>hello</b>']))
  globalThis.URL.createObjectURL = vi.fn(() => 'blob:mock')
  globalThis.URL.revokeObjectURL = vi.fn()
  vi.spyOn(HTMLAnchorElement.prototype, 'click').mockImplementation(function (this: HTMLAnchorElement) { downloads.push(this.download) })
})
afterEach(() => { cleanup(); vi.restoreAllMocks(); vi.clearAllMocks() })

async function open(mime_type: string, { name = 'out.txt', size_bytes = 2458 } = {}) {
  // An id of its own for each file: the blob cache outlives a test.
  const file = { file_id: String(id++).padStart(32, '0'), name, mime_type, size_bytes }
  render(
    <FileWindow entry={{ file, by: 'Build Agent', at: new Date(new Date().setHours(18, 27)).toISOString() }}>
      <button type="button">Open it</button>
    </FileWindow>,
  )
  expect(files.fetchRoomFileBlob).not.toHaveBeenCalled()
  fireEvent.click(screen.getByRole('button', { name: 'Open it' }))
  return screen.findByRole('dialog', { name })
}

describe('FileWindow', () => {
  it('shows who sent the file, when and its size, and gives the focus back', async () => {
    const dialog = await open('text/plain')
    expect(within(dialog).getByText('Build Agent sent it at 6:27 PM, 2.4 KB')).toBeInTheDocument()
    fireEvent.click(within(dialog).getAllByRole('button', { name: 'Close' })[0])
    await waitFor(() => expect(screen.getByRole('button', { name: 'Open it' })).toHaveFocus())
  })

  it.each(['text/html; charset=utf-8', 'text/csv', 'application/json', 'application/xml'])('shows %s as plain text', async mime => {
    const dialog = await open(mime)
    expect(await within(dialog).findByText('<b>hello</b>')).toBeInTheDocument()
    expect(dialog.querySelector('b, iframe')).toBeNull()
  })

  it('shows a picture', async () => {
    expect(await within(await open('image/png', { name: 'a.png' })).findByRole('img', { name: 'a.png' })).toHaveAttribute('src', 'blob:mock')
    fireEvent.keyDown(document.activeElement!, { key: 'Escape' })
    await waitFor(() => expect(screen.queryByRole('dialog')).toBeNull())
  })

  it.each([['audio/wav', 'audio'], ['video/mp4', 'video']])('plays %s', async (mime, tag) => {
    const dialog = await open(mime)
    await waitFor(() => expect(dialog.querySelector(tag)).toHaveAttribute('src', 'blob:mock'))
  })

  it.each([
    ['a kind it cannot show', 'application/pdf', 5],
    ['a picture that could run a script', 'image/svg+xml', 5],
    ['a text over 1 MB', 'text/plain', 1024 * 1024 + 1],
  ])('reads nothing of %s', async (_name, mime, size_bytes) => {
    const dialog = await open(mime, { size_bytes })
    expect(within(dialog).getByText('No preview for this kind of file. Download it to see it.')).toBeInTheDocument()
    expect(files.fetchRoomFileBlob).not.toHaveBeenCalled()
    fireEvent.click(within(dialog).getByRole('button', { name: 'Download' }))
    await waitFor(() => expect(downloads).toEqual(['out.txt']))
  })

  it('saves a file once however often it is clicked while it downloads', async () => {
    let arrive: (blob: Blob) => void = () => undefined
    files.fetchRoomFileBlob.mockReturnValue(new Promise<Blob>(resolve => { arrive = resolve }))
    const button = within(await open('application/pdf')).getByRole('button', { name: 'Download' })
    fireEvent.click(button)
    fireEvent.click(button)
    expect(files.fetchRoomFileBlob).toHaveBeenCalledTimes(1)
    // The native attribute would drop the focus; jsdom does not show that.
    expect(button).toBeEnabled()
    arrive(new Blob(['hello']))
    await waitFor(() => expect(button).toHaveAttribute('aria-disabled', 'false'))
    expect(downloads).toEqual(['out.txt'])
  })

  it.each(['text/plain', 'image/png'])('says when %s cannot be read, and keeps Download', async mime => {
    files.fetchRoomFileBlob.mockRejectedValue(new Error('File not found'))
    const dialog = await open(mime)
    expect(await within(dialog).findByText("The file couldn't load. Try to download it.")).toBeInTheDocument()
    fireEvent.click(within(dialog).getByRole('button', { name: 'Download' }))
    await waitFor(() => expect(toast.error).toHaveBeenCalledWith('Could not download out.txt'))
  })
})
