import type { SettingsField, SettingsView } from '@/lib/api/settings'

// A small slice of the backend registry; values are invented fixtures.
const base = {
  options: null,
  nullable: false,
  minimum: null,
  maximum: null,
  exclusive_minimum: null,
  source: 'default',
  restart_pending: false,
  depends_on: null,
} as const

export const FIELDS: SettingsField[] = [
  { ...base, key: 'backend.approval_deadline_hours', group: 'runs_agents', level: 'basic', apply: 'restart', label: 'Approval deadline (hours)', description: 'How long a message waits for your decision before it expires. For no limit, set null in config.json.', kind: 'number', nullable: true, exclusive_minimum: 0, maximum: 87600, default: 168, value: 168 },
  { ...base, key: 'backend.agent_health_check_enabled', group: 'runs_agents', level: 'basic', apply: 'restart', label: 'Agent health checks', description: 'Check from time to time that each agent still answers.', kind: 'boolean', default: true, value: true },
  { ...base, key: 'backend.agent_health_check_interval', group: 'runs_agents', level: 'basic', apply: 'restart', label: 'Time between checks (seconds)', description: '', kind: 'integer', exclusive_minimum: 0, default: 3600, value: 1800, source: 'config', depends_on: 'backend.agent_health_check_enabled' },
  { ...base, key: 'backend.local_agent_discovery_enabled', group: 'discovery', level: 'basic', apply: 'restart', label: 'Find local agents', description: 'Look for A2A agents on this computer.', kind: 'boolean', default: false, value: false },
  { ...base, key: 'backend.local_agent_discovery_port_start', group: 'discovery', level: 'basic', apply: 'restart', label: 'First port', description: '', kind: 'integer', minimum: 1, maximum: 65535, default: 9000, value: 9000, depends_on: 'backend.local_agent_discovery_enabled' },
  { ...base, key: 'backend.local_agent_discovery_port_end', group: 'discovery', level: 'basic', apply: 'restart', label: 'Last port', description: '', kind: 'integer', minimum: 1, maximum: 65535, default: 9999, value: 9999, depends_on: 'backend.local_agent_discovery_enabled' },
  { ...base, key: 'backend.log_level', group: 'logging', level: 'basic', apply: 'live', label: 'Log level', description: 'The least serious entries to keep. Applies right away.', kind: 'enum', options: ['DEBUG', 'INFO', 'WARNING', 'ERROR', 'CRITICAL'], default: 'INFO', value: 'INFO' },
  { ...base, key: 'backend.llm_gateway_max_attempts', group: 'advanced', level: 'advanced', apply: 'restart', label: 'Model call attempts', description: 'Attempts for each model call, the first one included.', kind: 'integer', minimum: 1, default: 2, value: 2 },
]

export function settingsView(overrides: Partial<SettingsView> = {}, fields: SettingsField[] = FIELDS): SettingsView {
  return {
    revision: 'rev-1',
    config_error: null,
    restart_pending: false,
    restart: { available: true, state: 'idle', error: null, updated_at: null },
    groups: [
      { id: 'runs_agents', label: 'Approvals and agents' },
      { id: 'discovery', label: 'Local agents' },
      { id: 'chat_memory', label: 'Chat' },
      { id: 'logging', label: 'Logs' },
      { id: 'advanced', label: 'Advanced' },
    ],
    fields,
    notices: [],
    system: {
      version: '0.4.7',
      deployment: 'image',
      port: 3100,
      listen: 'loopback',
      auth_mode: 'account',
      mcp_available: true,
      config_location: '~/.hybro/config.json',
    },
    ...overrides,
  }
}
