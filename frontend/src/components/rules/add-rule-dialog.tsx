'use client'

import { useId, useState, type FormEvent } from 'react'
import { ActionWindow, Buttons, Problem, type Opened } from '@/components/action-window'
import { LoadError } from '@/components/load-error'
import { Field, noteId } from '@/components/settings/form-rows'
import { DialogDescription } from '@/components/ui/dialog'
import { Select } from '@/components/ui/native-select'
import type { RuleAnswer } from '@/lib/api/rules'
import { RULE_ANSWER } from '@/lib/status'

export function AnswerOptions() {
  return Object.entries(RULE_ANSWER).map(([value, { label }]) => <option key={value} value={value}>{label}</option>)
}

/** The window "Add permission". `agents` are those without a rule, null while they load. */
export function AddRuleDialog({ agents, failed, onRetry, agentId, onAgent, busy, problem, onAdd, onClose, returnFocus }: Opened & {
  agents: { id: string; name: string }[] | null
  failed: boolean
  onRetry: () => void
  /** The chosen agent; any other text is no choice. */
  agentId: string
  onAgent: (agentId: string) => void
  busy: boolean
  problem: string | null
  onAdd: (agentId: string, answer: RuleAnswer) => void
}) {
  const id = useId()
  const [answer, setAnswer] = useState<RuleAnswer>('ask')
  const [tried, setTried] = useState(false)
  const chosen = agents?.find(agent => agent.id === agentId)?.id ?? ''
  const submit = (event: FormEvent) => {
    event.preventDefault()
    if (busy || failed || !agents) return
    setTried(true)
    if (chosen) onAdd(chosen, answer)
  }
  return (
    <ActionWindow title="Add permission" busy={busy} onClose={onClose} returnFocus={returnFocus}>
      <form onSubmit={submit} className="flex flex-col gap-[18px]">
        <DialogDescription className="sr-only">What Hybro does when a client sends a message to one agent.</DialogDescription>
        {failed ? <LoadError onRetry={onRetry}>Agents couldn&apos;t load.</LoadError> : (
          <Field id={`${id}-agent`} label="When a message goes to" error={tried && !chosen ? 'Choose an agent.' : null}>
            {/* Here also while the agents load, so that the focus starts on it. */}
            <Select
              id={`${id}-agent`}
              value={chosen}
              locked={busy}
              aria-invalid={tried && !chosen}
              aria-describedby={noteId(`${id}-agent`)}
              onChange={event => onAgent(event.target.value)}
            >
              <option value="">{agents ? 'Choose an agent' : 'Loading agents'}</option>
              {agents?.map(agent => <option key={agent.id} value={agent.id}>{agent.name}</option>)}
            </Select>
          </Field>
        )}
        <Field id={`${id}-answer`} label="Hybro should">
          <Select id={`${id}-answer`} value={answer} locked={busy} onChange={event => setAnswer(event.target.value as RuleAnswer)}><AnswerOptions /></Select>
        </Field>
        {problem ? <Problem>{problem}</Problem> : null}
        <Buttons action="Add permission" busy={busy} off={busy || failed || !agents} onCancel={onClose} />
      </form>
    </ActionWindow>
  )
}
