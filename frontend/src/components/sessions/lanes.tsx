'use client'

import { useMemo, type CSSProperties } from 'react'
import type { SessionClient, SessionStep } from '@/lib/api/session'
import { formatSessionDuration, HYBRO_CHAT_CLIENT_ID, sessionClientName } from '@/lib/session-format'
import { messageStatus, SESSION_STATUS } from '@/lib/status'
import { cn } from '@/lib/utils'

type PartKind = 'owner' | 'client' | 'working' | 'failed' | 'stopped'
interface Part { kind: PartKind; from: number; to: number }

const PART_COLOR: Record<PartKind, string> = {
  owner: 'bg-status-warning-fill',
  client: 'bg-status-client',
  working: 'bg-status-running',
  failed: 'bg-status-error',
  stopped: 'bg-status-offline',
}

// Pauses and held messages of hours would squeeze all else to a line.
const LONGEST_STRETCH_MS = 5 * 60_000

/** One message in the order of time: who was asked and when, and when its agent worked. */
function messageParts(step: SessionStep, clientId: string, now: number): Part[] {
  const start = Date.parse(step.sent_at)
  const active = step.state === 'working' || step.state === 'waiting_on_owner' || step.state === 'waiting_on_client'
  const end = Math.max(start, step.finished_at ? Date.parse(step.finished_at) : active ? now : start)
  const all: Part[] = []
  let cursor = start
  const add = (kind: PartKind, until: number) => {
    const to = Math.min(Math.max(until, cursor), end)
    all.push({ kind, from: cursor, to })
    cursor = to
  }
  for (const question of step.questions) {
    add('working', question.asked_at ? Date.parse(question.asked_at) : cursor)
    const forOwner = question.asked_by === 'system' || clientId === HYBRO_CHAT_CLIENT_ID
    add(forOwner ? 'owner' : 'client', question.resolved_at ? Date.parse(question.resolved_at) : question.outcome === 'pending' ? end : cursor)
  }
  if (step.questions.at(-1)?.outcome !== 'pending') add('working', end)

  const parts = all.filter(part => part.to > part.from)
  const status = messageStatus({ state: step.state, reason: step.reason, clientId })
  const last = status === 'failed' ? 'failed' : ['denied', 'rejected', 'canceled'].includes(status) ? 'stopped' : all[all.length - 1].kind
  // The end always shows, also when nothing happened before it.
  if (parts.at(-1)?.kind === 'working') parts[parts.length - 1] = { ...parts[parts.length - 1], kind: last }
  else if (parts.length === 0 || last === 'failed' || last === 'stopped') parts.push({ kind: last, from: end, to: end })
  return parts
}

/** Where each moment is on the lanes, with every stretch without an event cut to 5 minutes. */
function timeScale(parts: Part[]): { place: Map<number, number>; length: number } {
  const place = new Map<number, number>()
  let length = 0
  let before: number | null = null
  for (const moment of [...new Set(parts.flatMap(part => [part.from, part.to]))].sort((a, b) => a - b)) {
    if (before !== null) length += Math.min(moment - before, LONGEST_STRETCH_MS)
    place.set(moment, length)
    before = moment
  }
  return { place, length: length || 1 }
}

/** The agents of these messages, in the order they were asked. */
export function laneAgents(steps: SessionStep[]): Map<string, string> {
  const agents = new Map<string, string>()
  for (const { agent_id: id, agent_name: name } of steps) if (id && !agents.has(id)) agents.set(id, name ?? 'The agent')
  return agents
}

/**
 * One lane for each agent: when it got each message, and who it waited for. The
 * blocks are for the mouse only, because the messages below say the same.
 */
export function Lanes({ steps, client, now, selected, onSelect, onJump }: {
  steps: SessionStep[]
  client: SessionClient
  now: number
  selected: string | null
  onSelect: (agentId: string | null) => void
  onJump: (stepId: string) => void
}) {
  const clientId = client.client_id
  const { blocks, length } = useMemo(() => {
    const messages = steps.map(step => ({ step, parts: messageParts(step, clientId, now) }))
    const { place, length } = timeScale(messages.flatMap(({ parts }) => parts))
    const at = (moment: number) => place.get(moment)!
    return {
      length,
      blocks: messages.map(({ step, parts }) => {
        const left = at(parts[0].from)
        const width = at(parts[parts.length - 1].to) - left
        return { step, left, width, parts: parts.map(({ kind, from, to }) => ({ kind, share: width ? (at(to) - at(from)) / width : 1 })) }
      }),
    }
  }, [steps, clientId, now])

  return (
    <div className="flex max-h-[200px] flex-col gap-1 overflow-y-auto max-md:max-h-none">
      {[...laneAgents(steps)].map(([agentId, name]) => {
        const on = selected === agentId
        return (
          <div key={agentId} className={cn('flex h-[30px] shrink-0 items-center gap-2 rounded-lg bg-card pr-2 max-md:h-11', on && 'bg-accent ring-1 ring-inset ring-muted-foreground')}>
            <button
              type="button"
              aria-label={`Only ${name}`}
              aria-pressed={on}
              title={name}
              onClick={() => onSelect(on ? null : agentId)}
              className="h-full w-[132px] shrink-0 cursor-pointer truncate rounded-lg px-2.5 text-left text-[12.5px] -outline-offset-2 max-md:w-[104px]"
            >
              {name}
            </button>
            <div aria-hidden="true" className="relative h-[18px] min-w-0 flex-1">
              {blocks.filter(({ step }) => step.agent_id === agentId).map(({ step, left, width, parts }) => (
                <button
                  key={step.step_id}
                  type="button"
                  tabIndex={-1}
                  data-block={step.step_id}
                  title={[
                    step.prompt.split('\n')[0].slice(0, 120),
                    `${sessionClientName({ client })} to ${name}`,
                    [SESSION_STATUS[messageStatus({ state: step.state, reason: step.reason, clientId })].label, formatSessionDuration(step.duration_ms)].filter(Boolean).join(', '),
                  ].filter(Boolean).join('\n')}
                  onClick={() => onJump(step.step_id)}
                  style={{ '--left': `${100 * left / length}%`, '--width': `${100 * width / length}%` } as CSSProperties}
                  className="absolute left-[min(var(--left),calc(100%-10px))] w-[max(10px,var(--width))] top-0 flex h-full cursor-pointer overflow-hidden rounded-sm hover:brightness-125"
                >
                  <span className="w-1 shrink-0 bg-client-badge" />
                  {parts.map(({ kind, share }, index) => (
                    <span key={index} data-part={kind} style={{ flexGrow: share }} className={cn('min-w-0 basis-0', index === parts.length - 1 && 'min-w-1', PART_COLOR[kind])} />
                  ))}
                </button>
              ))}
            </div>
          </div>
        )
      })}
    </div>
  )
}
