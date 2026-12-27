'use client'

import { useId, useState, type FormEvent, type ReactNode } from 'react'
import { useQueryClient } from '@tanstack/react-query'
import { Eye, EyeOff, Plus } from 'lucide-react'
import { toast } from 'sonner'
import { ActionWindow, Buttons, Problem, Question, type Opened } from '@/components/action-window'
import { PlainHttpWarning } from '@/components/auth/plain-http-warning'
import { FIRST_PROGRAM, programOf, ProgramSetup } from '@/components/connect/program-setup'
import { useCopy } from '@/components/connect/use-copy'
import { Button } from '@/components/ui/button'
import { DialogDescription } from '@/components/ui/dialog'
import { Input } from '@/components/ui/input'
import { useClientRequest, useSetTokenRequirement } from '@/hooks/useClients'
import {
  clientErrorMessage, createClient, renameClient, revokeClient, rotateClient, type ClientView, type ClientWithToken,
} from '@/lib/api/clients'

const NAME_MAX = 120

/** For what a token shown or used here goes through. */
export function TokenHttpWarning() {
  return <PlainHttpWarning>This page is served over plain HTTP from another machine, so a token shown or pasted here, and every request a client sends with it, travels the network readable. Use HTTPS, through a reverse proxy in front of Hybro, before connecting from another machine.</PlainHttpWarning>
}

function NameField({ value, busy, onChange, note }: { value: string; busy: boolean; onChange: (value: string) => void; note?: string }) {
  const id = useId()
  return (
    <div className="flex flex-col gap-1.5">
      <label htmlFor={id} className="text-[13px] text-foreground/90">Name</label>
      <Input
        id={id}
        value={value}
        maxLength={NAME_MAX}
        readOnly={busy}
        autoComplete="off"
        placeholder="GitHub Actions"
        aria-describedby={note ? `${id}-note` : undefined}
        onChange={event => onChange(event.target.value)}
        className="rounded-lg border-0 px-[11px] max-md:h-11 md:text-[13.5px]"
      />
      {note ? <p id={`${id}-note`} className="text-[12.5px] text-muted-foreground">{note}</p> : null}
    </div>
  )
}

/**
 * The new token, this once. It is in the answer of the request and nowhere
 * else, and not in the page until it is shown; Copy copies the real one.
 */
function TokenStep({ client, program: first, children, onDone }: { client: ClientWithToken; program: string; children: ReactNode; onDone: () => void }) {
  const about = useId()
  const [visible, setVisible] = useState(false)
  const [program, setProgram] = useState(first)
  const copy = useCopy(() => setVisible(true))
  const end = client.token.slice(-4)
  const toggle = () => {
    setVisible(!visible)
    copy.clear()
  }
  const shown = visible ? client.token : `hybro_client_${'•'.repeat(18)}${end}`
  return (
    <>
      <DialogDescription className="text-[13.5px] text-foreground/90 wrap-anywhere">
        <span id={about}>{children} <strong className="font-medium text-foreground">{client.name}</strong>.</span>
      </DialogDescription>
      <div>
        <div className="flex items-center gap-3 rounded-[9px] bg-background py-2 pr-2 pl-[15px]">
          <span ref={copy.text('token')} tabIndex={-1} aria-hidden={!visible} className="min-w-0 flex-1 font-mono text-xs wrap-anywhere">{shown}</span>
          {visible ? null : <span className="sr-only">{`Token, hidden, ends in ${end}`}</span>}
          <Button variant="ghost" size="iconSm" className="max-md:size-11" aria-label={visible ? 'Hide token' : 'Show token'} title={visible ? 'Hide token' : 'Show token'} onClick={toggle}>
            {visible ? <EyeOff aria-hidden="true" /> : <Eye aria-hidden="true" />}
          </Button>
          {copy.button('token', client.token, 'token', { variant: 'default', autoFocus: true, 'aria-describedby': about, children: 'Copy token' })}
        </div>
        {copy.problem('token')}
      </div>
      <section aria-labelledby={`${about}-setup`}>
        <h3 id={`${about}-setup`} className="mb-1 text-[13px] text-foreground/90">Then set up your program</h3>
        <ProgramSetup copy={copy} program={program} onProgram={setProgram} token={client.token} shown={shown} />
      </section>
      <div className="flex justify-end"><Button variant="secondary" size="console" onClick={onDone}>Done</Button></div>
    </>
  )
}

function CreateWindow({ onClose, returnFocus }: Opened) {
  const [name, setName] = useState('')
  const { data: created, error, isPending: busy, mutate } = useClientRequest(createClient)
  const off = busy || !name.trim()
  const submit = (event: FormEvent) => {
    event.preventDefault()
    if (!off) mutate(name.trim())
  }
  return (
    <ActionWindow title={created ? `Connect ${created.name}` : 'Create client'} held={Boolean(created)} busy={busy} onClose={onClose} returnFocus={returnFocus}>
      {created ? <TokenStep client={created} program={FIRST_PROGRAM} onDone={onClose}>Step 2 of 2. This is the only time you see the token of</TokenStep> : (
        <form onSubmit={submit} className="flex flex-col gap-[18px]">
          <TokenHttpWarning />
          <NameField value={name} busy={busy} onChange={setName} note="You will see this name on its sessions." />
          <DialogDescription className="text-[13px]">Step 1 of 2. Next, you get its token and the setup for your program.</DialogDescription>
          {error ? <Problem>{clientErrorMessage(error, 'create')}</Problem> : null}
          <Buttons action="Create client" busy={busy} off={off} onCancel={onClose} />
        </form>
      )}
    </ActionWindow>
  )
}

/** The button that creates a client, with its window. `asked` only opens it: the window can show a token once, so nothing else closes it. */
export function CreateClient({ asked = false }: { asked?: boolean }) {
  const [open, setOpen] = useState(asked)
  const [before, setBefore] = useState(asked)
  if (asked !== before) {
    setBefore(asked)
    if (asked) setOpen(true)
  }
  const id = useId()
  return (
    <>
      <Button id={id} size="console" onClick={() => setOpen(true)}><Plus aria-hidden="true" />Create client</Button>
      {open ? <CreateWindow onClose={() => setOpen(false)} returnFocus={() => document.getElementById(id)?.focus()} /> : null}
    </>
  )
}

function RenameWindow({ client, onClose, returnFocus }: Opened & { client: ClientView }) {
  const queryClient = useQueryClient()
  const [name, setName] = useState(client.name)
  const { error, isPending: busy, mutate } = useClientRequest((value: string) => renameClient(client.client_id, value), () => {
    // The sessions carry the name.
    void queryClient.invalidateQueries({ queryKey: ['sessions'] })
    toast.success('Client renamed.')
    onClose()
  })
  const off = busy || !name.trim()
  const submit = (event: FormEvent) => {
    event.preventDefault()
    if (!off) mutate(name.trim())
  }
  return (
    <ActionWindow title="Rename client" busy={busy} onClose={onClose} returnFocus={returnFocus}>
      <form onSubmit={submit} className="flex flex-col gap-[18px]">
        <DialogDescription className="text-[13px]">Its sessions show the new name. The token stays the same.</DialogDescription>
        <NameField value={name} busy={busy} onChange={setName} />
        {error ? <Problem>{clientErrorMessage(error, 'other')}</Problem> : null}
        <Buttons action="Save" busy={busy} off={off} onCancel={onClose} />
      </form>
    </ActionWindow>
  )
}

function RotateWindow({ client, ...opened }: Opened & { client: ClientView }) {
  const { data: rotated, error, isPending: busy, mutate } = useClientRequest(() => rotateClient(client.client_id))
  return (
    <ActionWindow title={rotated ? 'Copy the new token' : `Rotate the token of ${client.name}?`} question={!rotated} held busy={busy} {...opened}>
      {rotated ? (
        <TokenStep client={rotated} program={programOf(client)} onDone={opened.onClose}>The old token stopped working. This is the only time you see the new token of</TokenStep>
      ) : (
        <Question
          text="The current token stops working at once, and you see a new one once. The client keeps its sessions."
          action="Rotate token"
          busy={busy}
          problem={error && clientErrorMessage(error, 'rotate')}
          onConfirm={() => mutate()}
          onCancel={opened.onClose}
        >
          <TokenHttpWarning />
        </Question>
      )}
    </ActionWindow>
  )
}

function RevokeWindow({ client, ...opened }: Opened & { client: ClientView }) {
  const { error, isPending: busy, mutate } = useClientRequest(() => revokeClient(client.client_id), () => {
    toast.success(`${client.name} revoked.`)
    opened.onClose()
  })
  return (
    <ActionWindow title={`Revoke ${client.name}?`} question busy={busy} {...opened}>
      <Question
        text="Its token stops working at once. Its sessions stay, and agents finish the messages they have. Nobody can answer a question an agent asked this client. This cannot be undone."
        action="Revoke"
        destructive
        busy={busy}
        problem={error && clientErrorMessage(error, 'other')}
        onConfirm={() => mutate()}
        onCancel={opened.onClose}
      />
    </ActionWindow>
  )
}

export type ClientAction = 'rename' | 'rotate' | 'revoke'

const ACTION_WINDOWS = { rename: RenameWindow, rotate: RotateWindow, revoke: RevokeWindow }

/** The window of one action. Mounted only while it is open. */
export function ClientActionWindow({ action, ...props }: Opened & { action: ClientAction; client: ClientView }) {
  const Window = ACTION_WINDOWS[action]
  return <Window {...props} />
}

/** Asks before the requirement of a token changes to `required`. */
export function RequirementWindow({ required, ...opened }: Opened & { required: boolean }) {
  const { error, isPending: busy, mutate } = useSetTokenRequirement(() => {
    toast.success(required ? 'Every request needs a client token now.' : 'Client tokens are not required anymore.')
    opened.onClose()
  })
  return (
    <ActionWindow title={required ? 'Require a client token?' : 'Stop requiring a client token?'} question busy={busy} {...opened}>
      <Question
        text={required
          ? 'Programs without a token are rejected from their next request on. Their sessions stay under "No token".'
          : 'Any program that can reach this Hybro could then send work to your agents without a token. You could not tell these programs apart.'}
        action={required ? 'Require tokens' : 'Stop requiring tokens'}
        destructive={!required}
        busy={busy}
        problem={error && clientErrorMessage(error, 'other')}
        onConfirm={() => mutate(required)}
        onCancel={opened.onClose}
      />
    </ActionWindow>
  )
}
