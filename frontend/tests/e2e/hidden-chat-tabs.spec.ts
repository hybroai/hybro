import { createServer, request, type Server, type ServerResponse } from 'node:http'
import type { AddressInfo } from 'node:net'
import { expect, test, type Page } from '@playwright/test'

// Over HTTP/1.1 a browser opens six connections to one site, and an open chat
// tab holds one. Route mocks open no connection, so this spec puts a small
// server in front of the app: it answers the API, holds the room streams open
// and passes everything else on. It needs no backend and no account.
//
// A headless browser never reports a tab as hidden, so the spec sets that
// itself. It proves that a tab told it is hidden frees its real connection, not
// that a browser tells it.
const streams = new Set<ServerResponse>()
let server: Server
let origin: string

const ROOM = { conversation_id: 'room-1', room_name: 'Room', room_owner_id: 'owner', room_owner_name: 'Owner', room_agent_set: {} }

function answer(path: string): unknown {
  if (path === 'auth/status') return { account_exists: true, owner: { user_id: 'owner', name: 'Owner', email: 'owner@example.com' } }
  if (path === 'agent/getAllAgents') return { success: true, agents: [] }
  if (path.endsWith('/messages')) return { success: true, message_list: [] }
  if (path.endsWith('/active-runs')) return { success: true, active_runs: [] }
  if (path.endsWith('/hitl/pending')) return { requests: [] }
  if (/^rooms\/room-\d$/.test(path)) return { success: true, active_runs: [], resolved_agents: [], room: ROOM }
  return undefined
}

function openStream(response: ServerResponse) {
  streams.add(response)
  response.on('close', () => streams.delete(response))
  response.writeHead(200, { 'Content-Type': 'text/event-stream', 'Cache-Control': 'no-cache' })
  const snapshot = { room_seq: 0, messages: [], tasks: [], hitl: { requests: [], resolved: [] }, streaming: {}, turn_lifecycle_schema: 1, turns: [] }
  for (const [type, data] of [['connected', { connection_id: 'c1', room_seq: 0 }], ['snapshot', snapshot]]) {
    response.write(`data: ${JSON.stringify({ type, conversation_id: 'room-1', timestamp: '2030-01-01T00:00:00Z', data })}\n\n`)
  }
}

test.beforeAll(async ({ baseURL }) => {
  const app = new URL(baseURL!)
  server = createServer((incoming, response) => {
    const path = incoming.url!.split('?')[0].split('/api/v1/')[1]
    if (path?.endsWith('/stream')) return openStream(response)
    if (path) {
      const json = answer(path)
      response.writeHead(json ? 200 : 404, { 'Content-Type': 'application/json' })
      return response.end(JSON.stringify(json ?? { detail: 'Not mocked' }))
    }
    incoming.pipe(request(
      { hostname: app.hostname, port: app.port, path: incoming.url, method: incoming.method, headers: { ...incoming.headers, host: app.host } },
      (reply) => {
        response.writeHead(reply.statusCode!, reply.headers)
        reply.pipe(response)
      },
    ).on('error', () => response.destroy()))
  })
  await new Promise<void>(resolve => server.listen(0, '127.0.0.1', resolve))
  origin = `http://127.0.0.1:${(server.address() as AddressInfo).port}`
})

test.afterAll(() => {
  server.closeAllConnections()
  server.close()
})

function setHidden(page: Page, hidden: boolean) {
  return page.evaluate(value => {
    Object.defineProperty(document, 'hidden', { configurable: true, value })
    document.dispatchEvent(new Event('visibilitychange'))
  }, hidden)
}

test('seven hidden chat tabs leave room for another page, and a shown one connects again', async ({ context }) => {
  test.setTimeout(90_000)
  const tabs: Page[] = []
  for (let index = 1; index <= 7; index++) {
    const page = await context.newPage()
    await page.goto(`${origin}/room/room-${index}`)
    // The last tabs may have to wait until the first ones pause.
    await expect(page.getByTestId('chat-input'), `chat tab ${index}`).toBeVisible({ timeout: 15_000 })
    await setHidden(page, true)
    tabs.push(page)
  }
  await expect.poll(() => streams.size, { timeout: 15_000 }).toBe(0)

  const other = await context.newPage()
  await other.goto(`${origin}/privacy`)
  await expect(other.getByRole('heading', { level: 1, name: 'Privacy Policy' })).toBeVisible()

  await setHidden(tabs[0], false)
  await expect.poll(() => streams.size).toBe(1)
})
