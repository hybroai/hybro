import type { SessionAgent, SessionClient } from '@/lib/api/session'

/** The client that Hybro's own chat is; the backend gives it this fixed id. */
export const HYBRO_CHAT_CLIENT_ID = 'hybro_orchestrator'

/** Who sent the session: its client, which the token proves. */
export function sessionClientName(session: { client: SessionClient }): string {
  return session.client.client_id === HYBRO_CHAT_CLIENT_ID ? 'Hybro Chat' : session.client.name
}

/** A failed message was canceled when its reason is `canceled:<who>`. */
export function isCanceled(reason: string | null): boolean {
  return reason === 'canceled' || Boolean(reason?.startsWith('canceled:'))
}

/**
 * The name the client gave itself, shown beside the client and never instead
 * of it; null when there is none or it only repeats the client's name.
 */
export function sessionClientLabel(session: { client_label: string | null, client: SessionClient }): string | null {
  const label = session.client_label?.trim()
  return label && label !== session.client.name ? label : null
}

// Session times are always shown in English, whatever the browser locale.
const LOCALE = 'en-US'
const TIME = { hour: 'numeric', minute: '2-digit' } as const
const clean = (text: string) => text.replace(/ /g, ' ')

export function formatSessionTime(value: string | null | undefined, timeZone?: string): string {
  if (!value) return ''
  const date = new Date(value)
  if (Number.isNaN(date.getTime())) return ''
  return clean(new Intl.DateTimeFormat(LOCALE, { month: 'short', day: 'numeric', ...TIME, timeZone }).format(date))
}

/** The time of a message, with its day unless that is `today` (a `toDateString`). */
export function formatMessageTime(value: string | null | undefined, today: string): string {
  const date = new Date(value ?? NaN)
  // Not cut out of the longer text: Safari writes "Dec 26 at 6:26 PM".
  return date.toDateString() === today ? clean(new Intl.DateTimeFormat(LOCALE, TIME).format(date)) : formatSessionTime(value)
}

/** A day, as "Today" or "Nov 28", with the year when that is another one. */
export function formatDay(value: string, now: number): string {
  const date = new Date(value)
  if (Number.isNaN(date.getTime())) return ''
  const today = new Date(now)
  if (date.toDateString() === today.toDateString()) return 'Today'
  const year = date.getFullYear() === today.getFullYear() ? undefined : 'numeric'
  return new Intl.DateTimeFormat(LOCALE, { month: 'short', day: 'numeric', year }).format(date)
}

/** How long ago, as "5 min ago". */
export function formatAgo(value: string, now: number): string {
  const minutes = Math.floor((now - Date.parse(value)) / 60_000)
  if (Number.isNaN(minutes)) return ''
  if (minutes < 1) return 'Just now'
  if (minutes < 60) return `${minutes} min ago`
  const hours = Math.floor(minutes / 60)
  if (hours < 24) return `${hours} h ago`
  return hours < 48 ? 'Yesterday' : `${Math.floor(hours / 24)} days ago`
}

export function formatSessionDuration(ms: number | null | undefined): string {
  if (ms == null || !Number.isFinite(ms) || ms < 0) return ''
  const seconds = Math.round(ms / 1000)
  if (seconds < 60) return `${seconds} s`
  const two = (big: string, rest: number, unit: string) => rest ? `${big} ${rest} ${unit}` : big
  const minutes = Math.floor(seconds / 60)
  if (minutes < 60) return two(`${minutes} min`, seconds % 60, 's')
  return two(`${Math.floor(minutes / 60)} h`, minutes % 60, 'min')
}

export function formatFileSize(bytes: number): string {
  const units = ['B', 'KB', 'MB', 'GB']
  let size = bytes
  while (Math.round(size) >= 1024 && units.length > 1) {
    size /= 1024
    units.shift()
  }
  return `${size < 10 ? Math.round(size * 10) / 10 : Math.round(size)} ${units[0]}`
}

export function sessionAgentNames(agents: readonly SessionAgent[]): string {
  return agents.map(agent => agent.name || agent.agent_id).join(', ')
}
