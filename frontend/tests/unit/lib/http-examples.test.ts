import { describe, expect, it } from 'vitest'
import { TOKEN_PLACEHOLDER } from '@/components/connect/client-setups'
import { httpExamples } from '@/components/connect/http-examples'

const BASE = 'https://hybro.example/api/v1'
const text = (id: string, base = BASE, token?: string) => httpExamples(base, token).find(example => example.id === id)!.text

describe('the HTTP examples', () => {
  it('finds an agent, sends it a message, and checks and follows the session', () => {
    expect(httpExamples(BASE).map(({ title, hint }) => [title, hint])).toEqual([
      ['Find an agent', 'Ranks your agents for a task'],
      ['Send a message', 'Starts a session and returns its ID'],
      ['Check a session', 'Returns the state and the replies'],
      ['Follow a session', 'Shows each change as it happens'],
    ])
    expect(text('find')).toBe(`curl --get \\
  --header 'Authorization: Bearer <client token>' \\
  --data-urlencode 'query=run integration tests' \\
  'https://hybro.example/api/v1/agents/search'`)
    expect(text('send')).toBe(`curl --request POST \\
  'https://hybro.example/api/v1/sessions/messages' \\
  --header 'Authorization: Bearer <client token>' \\
  --header 'Content-Type: application/json' \\
  --data '{
  "agent_id": "<agent_id>",
  "text": "Run the integration tests",
  "client_request_id": "<unique id>"
}'`)
    expect(text('check')).toBe(`curl --request GET \\
  --header 'Authorization: Bearer <client token>' \\
  'https://hybro.example/api/v1/sessions/<session_id>'`)
    expect(text('follow')).toBe(`curl -N \\
  --header 'Authorization: Bearer <client token>' \\
  'https://hybro.example/api/v1/sessions/<session_id>/events'`)
  })

  it('sends the token it is given with every request', () => {
    for (const example of httpExamples(BASE, 'hybro_client_fake')) {
      expect(example.text).toContain("--header 'Authorization: Bearer hybro_client_fake'")
      expect(example.text).not.toContain(TOKEN_PLACEHOLDER)
    }
  })

  it('quotes the address for the shell', () => {
    expect(text('find', "https://hybro.example/it's")).toContain(`'https://hybro.example/it'"'"'s/agents/search'`)
  })

  it('works before the address of the page is known', () => {
    expect(text('find', '/api/v1')).toContain("'/api/v1/agents/search'")
  })
})
