import { TOKEN_PLACEHOLDER } from './client-setups'

export interface HttpExample {
  id: string
  title: string
  hint: string
  text: string
}

function shellQuote(value: string): string {
  return `'${value.replace(/'/g, `'"'"'`)}'`
}

/** The requests of a client, to run in a terminal. `base` is the API address with its prefix. */
export function httpExamples(base: string, token: string = TOKEN_PLACEHOLDER): HttpExample[] {
  const authorization = `--header ${shellQuote(`Authorization: Bearer ${token}`)}`
  // Without session_id the send opens a session; the token names the client.
  const message = JSON.stringify({ agent_id: '<agent_id>', text: 'Run the integration tests', client_request_id: '<unique id>' }, null, 2)
  // Joined as text and not parsed: the base has no origin during server rendering.
  const at = (path: string) => shellQuote(`${base}${path}`)
  return [
    {
      id: 'find',
      title: 'Find an agent',
      hint: 'Ranks your agents for a task',
      text: `curl --get \\\n  ${authorization} \\\n  --data-urlencode 'query=run integration tests' \\\n  ${at('/agents/search')}`,
    },
    {
      id: 'send',
      title: 'Send a message',
      hint: 'Starts a session and returns its ID',
      text: `curl --request POST \\\n  ${at('/sessions/messages')} \\\n  ${authorization} \\\n  --header 'Content-Type: application/json' \\\n  --data ${shellQuote(message)}`,
    },
    {
      id: 'check',
      title: 'Check a session',
      hint: 'Returns the state and the replies',
      text: `curl --request GET \\\n  ${authorization} \\\n  ${at('/sessions/<session_id>')}`,
    },
    {
      id: 'follow',
      title: 'Follow a session',
      hint: 'Shows each change as it happens',
      // -N prints each event as it arrives; reconnect with a Last-Event-ID header.
      text: `curl -N \\\n  ${authorization} \\\n  ${at('/sessions/<session_id>/events')}`,
    },
  ]
}
