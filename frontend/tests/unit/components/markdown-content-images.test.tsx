import { afterEach, describe, expect, it, vi } from 'vitest'
import { act, cleanup, fireEvent, render, screen } from '@testing-library/react'
import { MarkdownContent } from '@/components/markdown-content'

vi.mock('@/hooks/useRoomFile', () => ({
  useRoomFile: () => ({ objectUrl: null, error: null }),
}))

afterEach(() => cleanup())

describe('MarkdownContent images', () => {
  it('does not request a remote image until the user clicks', () => {
    const { container } = render(
      <MarkdownContent content="![chart](https://images.example.com/chart.png)" />,
    )

    expect(container.querySelector('img')).toBeNull()
    fireEvent.click(screen.getByRole('button', { name: /Load image from images\.example\.com/ }))

    const img = container.querySelector('img')
    expect(img?.getAttribute('src')).toBe('https://images.example.com/chart.png')
    expect(img?.getAttribute('alt')).toBe('chart')
    expect(img?.getAttribute('referrerpolicy')).toBe('no-referrer')
  })

  it('loads a linked remote image without following the link', () => {
    const { container } = render(
      <MarkdownContent content="[![chart](https://images.example.com/chart.png)](https://example.com/report)" />,
    )

    const button = screen.getByRole('button', { name: /Load image from/ })
    const clickEvent = new MouseEvent('click', { bubbles: true, cancelable: true })
    act(() => { button.dispatchEvent(clickEvent) })

    expect(clickEvent.defaultPrevented).toBe(true)
    expect(container.querySelector('img')).not.toBeNull()
  })

  it('renders same-origin and inline images directly', () => {
    const dataUrl = 'data:image/png;base64,iVBORw0KGgo='
    const { container } = render(
      <MarkdownContent content={`![local](/static/logo.png)\n\n![inline](${dataUrl})`} />,
    )

    const sources = Array.from(container.querySelectorAll('img')).map((img) => img.getAttribute('src'))
    expect(sources).toContain('/static/logo.png')
    expect(screen.queryByRole('button', { name: /Load image from/ })).toBeNull()
  })

  it.each([false, true])('draws only the image of a picture element (streaming: %s)', (isStreaming) => {
    const { container } = render(
      <MarkdownContent
        isStreaming={isStreaming}
        content={'<picture><source srcset="https://images.example.com/wide.png"><img src="/static/logo.png" alt="logo"></picture>\n\n'
          + '<picture><source srcset="https://images.example.com/wide.png"><img src="https://images.example.com/chart.png" alt="chart"></picture>'}
      />,
    )

    expect(container.querySelector('source, [srcset]')).toBeNull()
    expect(Array.from(container.querySelectorAll('img')).map((img) => img.getAttribute('src'))).toEqual(['/static/logo.png'])

    fireEvent.click(screen.getByRole('button', { name: /Load image from images\.example\.com/ }))
    expect(container.querySelector('img[alt="chart"]')).toHaveAttribute('src', 'https://images.example.com/chart.png')
    expect(container.querySelector('source, [srcset]')).toBeNull()
  })

  it.each([undefined, 'conversation-markdown-body'])('requests no remote address by itself for any other markup (class: %s)', async (className) => {
    const url = 'https://media.example/x'
    const attributes = ['src', 'srcset', 'background', 'poster', 'data', 'href', 'xlink:href', 'action', 'icon', 'lowsrc', 'dynsrc']
      .map((name) => `${name}="${url}"`).join(' ') + ` style="background:url(${url})"`
    const tags = ['p', 'div', 'span', 'table', 'td', 'section', 'details', 'input type="image"', 'input type="checkbox"', 'video', 'audio',
      'track', 'embed', 'object', 'iframe', 'frame', 'link rel="stylesheet"', 'link rel="preload" as="image"', 'svg', 'image', 'use',
      'body', 'meta http-equiv="refresh"', 'form', 'button', 'base', 'style', 'img']
    const content = tags.map((tag) => `<${tag} ${attributes}>x</${tag.split(' ')[0]}>`).join('\n\n')
      + `\n\n<style>@import "${url}";</style>\n\n$$\\includegraphics{${url}}$$\n\n`
      + ['mermaid', 'html', 'svg', 'math', 'css'].map((language) => `\`\`\`${language}\n<img src="${url}">\n\`\`\``).join('\n\n')
    const { container } = render(<MarkdownContent content={content} className={className} />)
    await act(async () => { await new Promise((resolve) => setTimeout(resolve, 50)) })

    const carriers = Array.from(container.querySelectorAll('*')).flatMap((element) =>
      element.getAttributeNames()
        .filter((name) => element.getAttribute(name)!.includes('media.example'))
        .map((name) => `${element.tagName.toLowerCase()}[${name}]`))
    // These load nothing: a link, the title of the "Load image" button, and an action, as there is no form.
    expect(carriers.filter((carrier) => carrier !== 'button[title]' && carrier !== 'a[href]' && !carrier.endsWith('[action]'))).toEqual([])
    expect(container.querySelector('iframe, object, embed, video, audio, svg image, link, style, form')).toBeNull()
    expect(screen.getAllByRole('button', { name: /Load image from media\.example/ }).length).toBeGreaterThan(0)
  })
})
