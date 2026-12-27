// An owner route needs both halves of the sign-in: the cookie, and the token
// that the page keeps for Hybro's own address. Requires the live stack and the
// Echo Agent.
import { type APIRequestContext } from '@playwright/test'
import { BROWSER_TOKEN_HEADER, BROWSER_TOKEN_KEY } from '../../src/lib/browser-token'
import { agentServer } from './fixtures/agent-server'
import { expect, test } from './fixtures/auth'
import { API_BASE_URL } from './owner-sign-in'

const PICTURE = '<svg xmlns="http://www.w3.org/2000/svg" width="48" height="24"><rect width="48" height="24" fill="teal"/></svg>'

async function echoAgentId(request: APIRequestContext): Promise<string> {
  const response = await request.get(`${API_BASE_URL}/agent/getAllAgents?active_only=true`)
  expect(response.ok()).toBeTruthy()
  const { agents } = await response.json() as { agents: { agent_id: string; name: string }[] }
  const echo = agents.find(agent => agent.name === 'Echo Agent')
  if (!echo) throw new Error('Echo Agent is not registered')
  return echo.agent_id
}

/** A session in which the Echo Agent answered with `text`. */
async function answered(request: APIRequestContext, agentId: string, text: string): Promise<string> {
  const sent = await request.post(`${API_BASE_URL}/sessions/messages`, {
    data: { agent_id: agentId, text, client_request_id: `e2e-${Date.now()}`, client_label: 'E2E client' },
  })
  expect(sent.ok()).toBeTruthy()
  const { session_id: sessionId } = await sent.json() as { session_id: string }
  await expect.poll(async () => (await (await request.get(`${API_BASE_URL}/sessions/${sessionId}`)).json()).state, { timeout: 60_000 })
    .toBe('completed')
  return sessionId
}

test("an owner route needs the page's token next to the cookie", async ({ page, context, request, baseURL }) => {
  const origin = new URL(baseURL!).origin
  const host = new URL(baseURL!).hostname
  const other = await agentServer((asked, response) => {
    const picture = asked.url === '/picture'
    response.writeHead(200, { 'Content-Type': picture ? 'image/svg+xml' : 'text/html' }).end(picture ? PICTURE : '<p>agent</p>')
  })
  const agentId = await echoAgentId(request)
  let roomId = ''
  try {
    const at = `http://${host}:${other.port}`
    const sessionId = await answered(request, agentId, `Open [the page](${at}/page) or ![the picture](${at}/picture)`)
    await page.goto(`/sessions/${sessionId}`)
    const record = page.getByRole('list', { name: 'Session record' })
    const popup = page.waitForEvent('popup')
    await record.getByRole('link', { name: 'the page' }).click()
    await (await popup).waitForLoadState()
    await record.getByRole('button', { name: /Load image from/ }).click()
    await expect(record.getByRole('img', { name: 'the picture' })).toBeVisible()

    const browserToken = await page.evaluate(key => localStorage.getItem(key), BROWSER_TOKEN_KEY)
    const received = ['/page', '/picture'].map(path => other.requests.find(({ url }) => url === path)!.headers)
    for (const headers of received) {
      expect(headers.cookie).toContain('hybro_session=')
      const cookieOnly = { Cookie: headers.cookie!, Origin: origin }
      const read = await fetch(`${origin}/api/v1/auth/browsers`, { headers: cookieOnly })
      const write = await fetch(`${origin}/api/v1/auth/browsers/none`, { method: 'DELETE', headers: cookieOnly })
      expect([read.status, write.status]).toEqual([401, 401])
      const status = await fetch(`${origin}/api/v1/auth/status`, { headers: cookieOnly })
      expect(await status.json()).toEqual({ account_exists: true, owner: null })
      const whole = await fetch(`${origin}/api/v1/auth/browsers`, { headers: { ...cookieOnly, [BROWSER_TOKEN_HEADER]: browserToken! } })
      expect(whole.status).toBe(200)
    }

    // The page's own sign-in goes on: after a reload, in a second tab, on the event stream.
    await page.reload()
    await expect(record.getByRole('link', { name: 'the page' })).toBeVisible()
    const created = await request.post(`${API_BASE_URL}/rooms`, {
      data: { room_name: 'E2E owner session', room_owner_name: 'Owner', membership_seed_input: 'manual', room_agent_ids: [agentId] },
    })
    expect(created.ok()).toBeTruthy()
    roomId = (await created.json()).conversation_id
    const second = await context.newPage()
    const stream = second.waitForResponse(response => new URL(response.url()).pathname.endsWith(`/sse/room/${roomId}/stream`))
    await second.goto(`/room/${roomId}`)
    expect((await stream).status()).toBe(200)
    await expect(second).toHaveURL(new RegExp(`/room/${roomId}$`))
  } finally {
    other.close()
    if (roomId) await request.delete(`${API_BASE_URL}/rooms/${roomId}`)
  }
})

test('a link in an answer to a file of Hybro is its label only', async ({ page, request }) => {
  const file = '/api/v1/files/0123456789abcdef0123456789abcdef/content'
  const sessionId = await answered(request, await echoAgentId(request), `Here is [the report](${file}).`)
  await page.goto(`/sessions/${sessionId}`)
  const record = page.getByRole('list', { name: 'Session record' })
  await expect(record.getByText('the report', { exact: false }).last()).toBeVisible()
  await expect(record.getByRole('link', { name: 'the report' })).toHaveCount(0)
})
