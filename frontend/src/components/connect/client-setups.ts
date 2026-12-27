import { buildMcpConfig } from '@/lib/mcp'

/** Stands for the token in a text shown before one is created. */
export const TOKEN_PLACEHOLDER = '<client token>'

export interface ClientSetup {
  id: string
  label: string
  /** The text the user runs or pastes. */
  snippet: string
  /** Where the snippet goes. */
  hint: string
}

/** Each program's MCP setup, sending the client token as `Authorization: Bearer`. */
export function clientSetups(url: string, token: string = TOKEN_PLACEHOLDER): ClientSetup[] {
  const authorization = `Bearer ${token}`
  const headers = { Authorization: authorization }
  return [
    { id: 'claude-code', label: 'Claude Code', snippet: `claude mcp add --transport http hybro ${url} --header 'Authorization: ${authorization}'`, hint: 'Run this in a terminal' },
    { id: 'cursor', label: 'Cursor', snippet: JSON.stringify({ mcpServers: { hybro: { url, headers } } }, null, 2), hint: 'Add this to .cursor/mcp.json' },
    { id: 'codex', label: 'Codex', snippet: `[mcp_servers.hybro]\nurl = "${url}"\nhttp_headers = { Authorization = "${authorization}" }`, hint: 'Add this to ~/.codex/config.toml' },
    { id: 'vscode', label: 'VS Code', snippet: JSON.stringify({ servers: { hybro: { type: 'http', url, headers } } }, null, 2), hint: 'Add this to .vscode/mcp.json' },
    { id: 'other', label: 'Other', snippet: buildMcpConfig(url, token), hint: 'The usual mcpServers entry. Where it goes depends on your program.' },
  ]
}
