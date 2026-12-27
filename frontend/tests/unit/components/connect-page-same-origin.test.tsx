import { afterEach, describe, expect, it, vi } from 'vitest'
import { renderToString } from 'react-dom/server'
import { QueryClient, QueryClientProvider } from '@tanstack/react-query'
import { cleanup, render, screen } from '../../utils/test-utils'
import { ConnectPage } from '@/components/connect/connect-page'

// Behind one port the projection has an empty API base URL.
vi.mock('@/lib/config', () => ({ publicConfig: () => ({ api_base_url: '', api_prefix: '/api/v1' }) }))
vi.mock('next/navigation', () => ({
  useSearchParams: () => new URLSearchParams('with=http'),
  usePathname: () => '/connect',
  useRouter: () => ({ replace: vi.fn() }),
}))

afterEach(cleanup)

describe('Connect with a same-origin API', () => {
  it('server-renders the requests before the page origin is known', () => {
    const html = renderToString(
      <QueryClientProvider client={new QueryClient()}>
        <ConnectPage />
      </QueryClientProvider>,
    )
    expect(html).toContain('/api/v1/agents/search')
  })

  it('shows the page origin with the API prefix as the address', () => {
    render(<ConnectPage />)
    expect(screen.getByText(`${window.location.origin}/api/v1`)).toBeInTheDocument()
  })
})
