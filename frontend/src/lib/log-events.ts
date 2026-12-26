/** The common events of the log in plain words. Any other event shows by its own name. */
const SAYS = new Map([
  ['agent_deactivated', 'Agent went offline'],
  ['agent_health_probe_failed', 'Agent did not answer'],
  ['job_run_completed', 'Background job finished'],
  ['local_agent_discovery_cycle_failed', 'Search for local agents failed'],
  ['provider_config_reloaded', 'Model provider changed'],
  ['startup_completed', 'Hybro started'],
])

/** `step_call_ended`, by its state. */
const WORK_ENDED = new Map<unknown, string>([
  ['done', 'Agent finished its work'],
  ['failed', 'Agent could not finish'],
  ['canceled', 'Agent was stopped'],
  ['waiting', 'Agent is waiting for an answer'],
])

export function logEventText({ event, fields }: { event: string; fields: Record<string, unknown> }): string {
  const words = event === 'step_call_ended' ? WORK_ENDED.get(fields.state) : SAYS.get(event)
  if (words) return words
  const name = event.replaceAll('_', ' ')
  return name.charAt(0).toUpperCase() + name.slice(1)
}
