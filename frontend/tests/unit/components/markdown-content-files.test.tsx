import { afterEach, describe, expect, it, vi } from 'vitest'
import { cleanup, render, screen } from '@testing-library/react'
import { MarkdownContent } from '@/components/markdown-content'
import { ContentPart } from '@/components/sessions/conversation'

const roomFile = vi.fn((_fileId: string | undefined) => ({ objectUrl: 'blob:file' as string | null, error: null }))
vi.mock('@/hooks/useRoomFile', () => ({ useRoomFile: (fileId: string | undefined) => roomFile(fileId) }))

afterEach(() => {
  cleanup()
  roomFile.mockClear()
})

const FILE = '/api/v1/files/0123456789abcdef0123456789abcdef/content'
const PLACES: [string, (content: string) => React.ReactElement][] = [
  ['chat', content => <MarkdownContent className="conversation-markdown-body" content={content} />],
  ['the session page', content => <ContentPart part={{ type: 'markdown', text: content }} />],
]

// A browser opens a link without the page's header, so a link to a file of
// Hybro cannot work. The file is listed under the answer.
describe.each(PLACES)('an address of a Hybro file in an answer in %s', (_place, draw) => {
  it.each([
    FILE,
    `${FILE}?download=1`,
    `${FILE}#page=2`,
    `${window.location.origin}${FILE}`,
  ])('is only its label as a link: %s', (address) => {
    const { container } = render(draw(`See [the **report**](${address}) here.`))
    expect(container.querySelector('a')).toBeNull()
    expect(container).toHaveTextContent('See the report here.')
  })

  it.each([
    'https://files.example.com/api/v1/files/abc/content',
    `${window.location.origin}/sessions/abc`,
    '/agents/agent-1',
  ])('leaves any other link: %s', (address) => {
    render(draw(`[there](${address})`))
    expect(screen.getByRole('link', { name: 'there' }).getAttribute('href')).toBe(address)
  })

  it.each([FILE, `${FILE}?download=1`, `${window.location.origin}${FILE}`])('is loaded with the sign-in as a picture: %s', (address) => {
    const { container } = render(draw(`![chart](${address})`))
    expect(roomFile).toHaveBeenCalledWith('0123456789abcdef0123456789abcdef')
    expect(Array.from(container.querySelectorAll('img')).map(img => img.getAttribute('src'))).toEqual(['blob:file'])
  })
})
