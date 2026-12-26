const withId = (base: string, id: string) => `${base}/${encodeURIComponent(id)}`

export const routes = {
  overview: '/',
  about: '/about',
  pricing: '/pricing',
  chat: '/chat',
  room: (id: string) => withId('/room', id),
  sessions: '/sessions',
  session: (id: string) => withId('/sessions', id),
  /** The session page at one message; its id is the client's own text. */
  sessionMessage: (id: string, stepId: string) => `${withId('/sessions', id)}?${new URLSearchParams({ message: stepId })}`,
  /** The sessions list with these filters; `failed` counts only with `updated` 30d. */
  sessionsWith: ({ agent, client, updated, failed }: { agent?: string; client?: string; updated?: 'today' | '7d' | '30d'; failed?: boolean }) => {
    const query = new URLSearchParams(Object.entries({ agent, client, updated, failed: failed && '1' }).filter((entry): entry is [string, string] => Boolean(entry[1])))
    return query.size ? `/sessions?${query}` : '/sessions'
  },
  rules: '/rules',
  agents: '/agents',
  agent: (id: string) => withId('/agents', id),
  groups: '/groups',
  group: (id: string) => withId('/groups', id),
  /** The agents list with the window "Add agent". */
  addAgent: '/agents?add=1',
  network: '/network',
  networkWith: (query: string) => (query ? `/network?${query}` : '/network'),
  clients: '/clients',
  client: (id: string) => withId('/clients', id),
  connect: '/connect',
  /** Connect at the tab of one program. */
  connectWith: (program: string) => `/connect?${new URLSearchParams({ with: program })}`,
  account: '/account',
  settings: '/settings',
  settingsModelProvider: '/settings/model-provider',
  settingsConfiguration: '/settings/configuration',
  settingsSystem: '/settings/system',
} as const
