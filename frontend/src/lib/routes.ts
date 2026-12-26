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
  sessionsFromClient: (clientId: string) => `/sessions?${new URLSearchParams({ client: clientId })}`,
  rules: '/rules',
  network: '/network',
  networkWith: (query: string) => (query ? `/network?${query}` : '/network'),
  networkAgent: (id: string) => withId('/network/agents', id),
  registerAgent: '/network/agents/new',
  connectClients: '/connect/clients',
  connectMcp: '/connect/mcp',
  connectApi: '/connect/api',
  account: '/account',
  settings: '/settings',
  settingsModelProvider: '/settings/model-provider',
  settingsConfiguration: '/settings/configuration',
  settingsSystem: '/settings/system',
} as const
