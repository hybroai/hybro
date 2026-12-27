'use client'

import { useId, useRef, useState, type FormEvent } from 'react'
import { useMutation } from '@tanstack/react-query'
import { toast } from 'sonner'
import { ActionWindow, Buttons, Problem, Question, type Opened } from '@/components/action-window'
import { AgentAvatar } from '@/components/agents/agent-avatar'
import { GROUP_PICKER_ID } from '@/components/group-selector'
import { LoadError } from '@/components/load-error'
import { StatusIndicator } from '@/components/status-indicator'
import { Checkbox } from '@/components/ui/checkbox'
import { DialogDescription } from '@/components/ui/dialog'
import { Input } from '@/components/ui/input'
import { Skeleton } from '@/components/ui/skeleton'
import type { useGroupManagement } from '@/hooks/useGroupManagement'
import { useDirectory } from '@/hooks/useDirectory'
import { AGENT_STATUS, agentName, agentStatusKey } from '@/lib/agent-list-state'
import type { Agent } from '@/lib/types/agent'
import type { AgentGroup, AgentGroupUpdateRequest } from '@/lib/types/agent-group'
import { groupDescription } from '@/lib/use-case-team'

const NAME_MAX = 120
const LABEL = 'text-[13px] text-foreground/90'
const NOTE = 'text-[12.5px] text-muted-foreground'

// Hybro often runs on this computer: a browser that reports no network must not
// hold the request back, which would lock the window.
const REQUEST = { networkMode: 'always' } as const

/** The agents by name, then those of the group that are gone. */
function AgentBoxes({ agents, removed, chosen, onToggle }: { agents: Agent[]; removed: string[]; chosen: readonly string[]; onToggle: (id: string) => void }) {
  const box = (id: string) => <Checkbox checked={chosen.includes(id)} onCheckedChange={() => onToggle(id)} className="max-md:size-[18px]" />
  const row = 'flex min-h-[38px] min-w-0 cursor-pointer items-center gap-2.5 rounded-[7px] px-2 py-1.5 text-[13.5px] hover:bg-accent max-md:min-h-11'
  if (!agents.length && !removed.length) return <p className="text-[13.5px] text-muted-foreground">No agents yet. Add one on the Agents page first.</p>
  return (
    // `relative`: Radix puts a hidden input beside each box, which would stretch the window.
    <div className="relative -mx-2 grid max-h-[250px] grid-cols-2 gap-x-2 gap-y-0.5 overflow-y-auto max-md:grid-cols-1">
      {agents.map(agent => {
        const status = agentStatusKey(agent)
        return (
          <label key={agent.agent_id} className={row}>
            {box(agent.agent_id)}
            <AgentAvatar agentId={agent.agent_id} icon={agent.icon_url} />
            <span className="min-w-0 flex-1">
              <span className="block truncate">{agentName(agent)}</span>
              {status === 'online' ? null : <>{' '}<StatusIndicator view={AGENT_STATUS[status]} className="gap-1.5 text-xs" /></>}
            </span>
          </label>
        )
      })}
      {removed.map(id => (
        <label key={id} className={row}>
          {box(id)}
          <AgentAvatar agentId={id} icon={undefined} />
          <span className="min-w-0 flex-1 text-muted-foreground"><span className="block truncate">Removed agent</span>{' '}<span className="block truncate font-mono text-[11px]">{id}</span></span>
        </label>
      ))}
    </div>
  )
}

/** Creates a group, or edits `group`. After a save it stays, and nothing in it can be pressed, until `onSaved` takes it away. */
export function GroupWindow({ group, onSaved, ...opened }: Opened & { group?: AgentGroup; onSaved: (group: AgentGroup) => void }) {
  const id = useId()
  const { records, agentsError, refreshAgents, create, update } = useDirectory()
  const [before] = useState(() => ({ name: group?.name ?? '', description: group ? groupDescription(group) : '', agents: [...new Set(group?.agents)] }))
  const [name, setName] = useState(before.name)
  const [description, setDescription] = useState(before.description)
  const [chosen, setChosen] = useState(before.agents)
  // The problems show from the first try to save.
  const [tried, setTried] = useState(false)
  const nameBox = useRef<HTMLInputElement>(null)
  const agentBoxes = useRef<HTMLFieldSetElement>(null)

  const { mutate, isPending, isSuccess, isError } = useMutation({
    ...REQUEST,
    mutationFn: (fields: Omit<AgentGroupUpdateRequest, 'group_id'>) => group
      ? update(group.group_id, fields)
      : create({ name: name.trim(), description: description.trim(), agentIds: chosen }),
    onSuccess: () => { toast.success(group ? 'Group saved.' : 'Group created.') },
  })
  const busy = isPending || isSuccess
  const agentsChanged = chosen.length !== before.agents.length || chosen.some(agent => !before.agents.includes(agent))
  const noName = !name.trim()
  // A group without agents can still get another name.
  const noAgents = !chosen.length && (!group || agentsChanged)

  const submit = (event: FormEvent) => {
    event.preventDefault()
    if (busy || !records) return
    setTried(true)
    if (noName) return nameBox.current?.focus()
    if (noAgents) return agentBoxes.current?.querySelector('button')?.focus()
    // Only what changed: the route calls a change of nothing a failure, and
    // agents that another tab added stay.
    const fields = {
      ...(name.trim() !== before.name && { name: name.trim() }),
      ...(description.trim() !== before.description && { description: description.trim() }),
      ...(agentsChanged && { agents: chosen }),
    }
    if (group && !Object.keys(fields).length) return opened.onClose()
    // Not when the owner left the page in between.
    mutate(fields, { onSuccess: saved => onSaved(saved) })
  }

  const agents = records?.toSorted((a, b) => agentName(a).localeCompare(agentName(b), 'en'))
  return (
    <ActionWindow title={group ? 'Edit group' : 'Create group'} held busy={busy} {...opened}>
      <DialogDescription className="sr-only">Its name, a description and the agents in it.</DialogDescription>
      <form onSubmit={submit} noValidate className="flex flex-col gap-[18px]">
        <div className="flex flex-col gap-1.5">
          <label htmlFor={`${id}-name`} className={LABEL}>Name</label>
          <Input
            ref={nameBox}
            id={`${id}-name`}
            value={name}
            maxLength={NAME_MAX}
            readOnly={busy}
            autoComplete="off"
            placeholder="Engineering"
            aria-invalid={tried && noName}
            aria-describedby={tried && noName ? `${id}-no-name` : undefined}
            onChange={event => setName(event.target.value)}
            className="rounded-lg border-0 px-[11px] max-md:h-11 md:text-[13.5px]"
          />
          {tried && noName ? <p id={`${id}-no-name`} className="text-[13px] text-status-error">Enter a name.</p> : null}
        </div>
        <div className="flex flex-col gap-1.5">
          <label htmlFor={`${id}-text`} className={LABEL}>Description (optional)</label>
          <textarea
            id={`${id}-text`}
            value={description}
            rows={2}
            readOnly={busy}
            aria-describedby={`${id}-note`}
            onChange={event => setDescription(event.target.value)}
            className="w-full resize-none rounded-lg bg-muted px-[11px] py-2 text-base placeholder:text-muted-foreground md:text-[13.5px]"
          />
          <p id={`${id}-note`} className={NOTE}>Clients see it when they look for a group.</p>
        </div>
        <fieldset ref={agentBoxes} aria-describedby={tried && noAgents ? `${id}-no-agents` : undefined} className="min-w-0">
          <legend className={`mb-1.5 ${LABEL}`}>Agents</legend>
          {agents ? (
            <AgentBoxes
              agents={agents}
              removed={[...new Set([...before.agents, ...chosen])].filter(agentId => !agents.some(agent => agent.agent_id === agentId))}
              chosen={chosen}
              onToggle={agentId => { if (!busy) setChosen(chosen.includes(agentId) ? chosen.filter(item => item !== agentId) : [...chosen, agentId]) }}
            />
          ) : agentsError !== null ? <LoadError onRetry={() => { void refreshAgents() }}>The agents couldn&apos;t load.</LoadError>
            : <Skeleton role="status" aria-label="Loading agents" className="h-24" />}
          {tried && noAgents && agents ? <p id={`${id}-no-agents`} className="mt-1.5 text-[13px] text-status-error">Choose at least one agent.</p> : null}
        </fieldset>
        {isError ? <Problem>The group couldn&apos;t be saved. Try again.</Problem> : null}
        <Buttons action={group ? 'Save' : 'Create group'} busy={busy} off={busy || !records} onCancel={opened.onClose} />
      </form>
    </ActionWindow>
  )
}

/** Asks, and deletes. As the other window it stays until `onDeleted` takes it away. */
export function DeleteGroupWindow({ group, onDeleted, ...opened }: Opened & { group: AgentGroup; onDeleted: () => void }) {
  const { remove } = useDirectory()
  const { mutate, isPending, isSuccess, isError } = useMutation({
    ...REQUEST,
    mutationFn: () => remove(group.group_id),
    onSuccess: () => { toast.success('Group deleted.') },
  })
  const busy = isPending || isSuccess
  return (
    <ActionWindow title={`Delete ${group.name}?`} question busy={busy} {...opened}>
      <Question
        text="The agents in it stay. Chats that use this group keep their agents."
        action="Delete"
        destructive
        busy={busy}
        problem={isError ? "The group couldn't be deleted. Try again." : null}
        onConfirm={() => mutate(undefined, { onSuccess: onDeleted })}
        onCancel={opened.onClose}
      />
    </ActionWindow>
  )
}

/** The window that the group picker of a chat opened. */
export function PickedGroupWindow({ gm, onCreated }: { gm: ReturnType<typeof useGroupManagement>; onCreated?: () => void }) {
  if (!gm.groupAction) return null
  const { type, group } = gm.groupAction
  const close = () => {
    gm.setGroupAction(null)
    // Also after a failure: Hybro may have done it, with its answer lost.
    void gm.handleGroupsChange()
  }
  // The menu item that opened it is gone.
  const opened = { onClose: close, returnFocus: () => document.getElementById(GROUP_PICKER_ID)?.focus() }
  if (type === 'delete' && group) return <DeleteGroupWindow group={group} onDeleted={close} {...opened} />
  return (
    <GroupWindow
      group={group}
      onSaved={saved => {
        if (!group) {
          gm.handleGroupCreated(saved)
          onCreated?.()
        }
        close()
      }}
      {...opened}
    />
  )
}
