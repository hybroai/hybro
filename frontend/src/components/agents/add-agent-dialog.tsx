'use client'

import { useEffect, useId, useRef, useState, type FormEvent } from 'react'
import { useRouter } from 'next/navigation'
import { useQueryClient } from '@tanstack/react-query'
import { Loader2 } from 'lucide-react'
import { toast } from 'sonner'
import { StatusIndicator } from '@/components/status-indicator'
import { Button } from '@/components/ui/button'
import { Collapsible, CollapsibleContent, CollapsibleTrigger } from '@/components/ui/collapsible'
import { Dialog, DialogContent, DialogFooter, DialogTitle } from '@/components/ui/dialog'
import { Input } from '@/components/ui/input'
import { discoverLocalAgents, registerAgent, registrationConflictMessage } from '@/lib/api/agent'
import { inspectA2AConnection, inspectAgentCard } from '@/lib/api/inspection'
import { routes } from '@/lib/routes'
import type { AgentCard } from '@/lib/types/agent'

const ADAPTER = 'https://github.com/hybroai/a2a-adapter'
const INPUT = 'rounded-[7px] px-2.5 text-[13.5px] max-md:h-11 max-md:text-base md:text-[13.5px]'
const WAIT = 'aria-disabled:cursor-not-allowed aria-disabled:opacity-50'
// The text of a request that failed can hold the address, so it is never shown.
const NO_CHECK = "Hybro couldn't check this address. Try again."

function isWebAddress(text: string): boolean {
  return /^https?:\/\//i.test(text) && URL.canParse(text)
}

/**
 * The window "Add agent": checks the address, shows what is there, then adds it.
 * The address can hold a secret, so it stays in this window only.
 */
export function AddAgentDialog({ onClose, returnFocus }: { onClose: () => void; returnFocus: () => void }) {
  const router = useRouter()
  const queryClient = useQueryClient()
  const form = useId()
  const [address, setAddress] = useState('')
  const [found, setFound] = useState<{ url: string; card: AgentCard; problems: string[] } | null>(null)
  const [error, setError] = useState<string | null>(null)
  // One thing at a time.
  const [busy, setBusy] = useState<'check' | 'add' | 'search' | null>(null)
  // An answer counts only for the address it was asked for, while the window is open.
  const epoch = useRef(0)
  useEffect(() => () => { epoch.current += 1 }, [])

  const change = (value: string) => {
    epoch.current += 1
    setAddress(value)
    setFound(null)
    setError(null)
    setBusy(now => (now === 'check' ? null : now))
  }
  // The lists here, and Chat's own.
  const refreshLists = () => {
    void queryClient.invalidateQueries({ queryKey: ['networks'] })
    void queryClient.invalidateQueries({ queryKey: ['agents'] })
  }

  const check = async () => {
    const url = address.trim()
    const now = ++epoch.current
    setFound(null)
    setError(null)
    if (!isWebAddress(url)) return setError('Enter the full address, starting with http:// or https://.')
    setBusy('check')
    const answer = await inspectAgentCard({ agent_url: url }).catch(() => null)
    if (now !== epoch.current) return
    setBusy(null)
    if (answer?.agent_card) setFound({ url, card: answer.agent_card, problems: answer.result })
    else setError(answer?.result[0] ?? NO_CHECK)
  }

  const add = async (url: string, name: string) => {
    const now = epoch.current
    setError(null)
    setBusy('add')
    let refused: string | undefined
    try {
      const { success, agent } = await registerAgent({ agent_url: url })
      if (success) {
        refreshLists()
        toast.success(`${name} added.`)
        if (now === epoch.current) router.replace(agent ? routes.agent(agent.agent_id) : routes.agents)
        return
      }
    } catch (failure) {
      refused = registrationConflictMessage(failure)
    }
    if (now !== epoch.current) return
    setBusy(null)
    setError(refused ?? "The agent couldn't be added. Try again.")
  }

  const good = found !== null && !found.problems.length
  const submit = (event: FormEvent) => {
    event.preventDefault()
    if (busy) return
    if (good) void add(found.url, found.card.name)
    else void check()
  }

  return (
    <Dialog open onOpenChange={() => { if (busy !== 'add') onClose() }}>
      <DialogContent
        aria-describedby={undefined}
        onCloseAutoFocus={event => {
          event.preventDefault()
          returnFocus()
        }}
        className="max-h-[calc(100dvh-24px)] max-w-[min(520px,calc(100%-24px))] grid-cols-[minmax(0,1fr)] overflow-y-auto border-0 px-5 pt-[18px] pb-5 text-[13.5px] sm:max-w-[min(520px,calc(100%-24px))]"
      >
        <DialogTitle>Add agent</DialogTitle>
        <form id={form} noValidate onSubmit={submit} className="flex flex-col gap-1.5">
          <label htmlFor={`${form}-address`} className="text-[13px]">Agent address</label>
          <Input
            id={`${form}-address`}
            inputMode="url"
            autoComplete="off"
            autoCapitalize="none"
            spellCheck={false}
            value={address}
            readOnly={busy === 'add'}
            onChange={event => change(event.target.value)}
            placeholder="https://agents.example.com/support"
            aria-describedby={`${form}-help`}
            aria-invalid={error !== null && !found}
            className={INPUT}
          />
          <p id={`${form}-help`} className="text-[12.5px] text-muted-foreground">Any agent that speaks A2A. Hybro reads its Agent Card from here.</p>
          <p className="text-[12.5px] text-muted-foreground">
            Your agent doesn&apos;t speak A2A yet? Use <a href={ADAPTER} target="_blank" rel="noopener noreferrer" className="text-link underline-offset-[3px] hover:underline">a2a-adapter</a>.
          </p>
        </form>

        <div role="status" className="empty:hidden">
          {found ? <Found card={found.card} problems={found.problems} /> : null}
        </div>
        {error ? <p role="alert" className="text-[13px] text-status-error">{error}</p> : null}
        {good ? <ConnectionTest url={found.url} card={found.card} /> : null}

        <DialogFooter className="flex-row justify-end">
          <Button variant="secondary" size="console" className={WAIT} aria-disabled={busy === 'add'} onClick={() => { if (busy !== 'add') onClose() }}>Cancel</Button>
          <Button type="submit" form={form} size="console" className={WAIT} aria-disabled={busy !== null}>
            {busy === 'check' || busy === 'add' ? <Loader2 className="animate-spin" aria-hidden="true" /> : null}
            {good ? 'Add agent' : found ? 'Check again' : 'Check address'}
          </Button>
        </DialogFooter>
        <LocalAgents
          searching={busy === 'search'}
          disabled={busy !== null}
          onSearching={searching => setBusy(searching ? 'search' : null)}
          onSearched={refreshLists}
          onAdded={onClose}
        />
      </DialogContent>
    </Dialog>
  )
}

function Found({ card, problems }: { card: AgentCard; problems: string[] }) {
  return (
    <div className="flex flex-col gap-[5px] rounded-[9px] bg-background px-4 py-3.5 wrap-anywhere">
      <StatusIndicator view={problems.length ? { label: "This agent's card has problems:", tone: 'failed' } : { label: 'Agent found', tone: 'done' }} className="gap-[7px] text-[13px]" />
      {problems.length ? <ul className="list-disc pl-5">{problems.map(problem => <li key={problem}>{problem}</li>)}</ul> : (
        <>
          <b className="font-medium">{card.name}</b>
          {card.description ? <p>{card.description}</p> : null}
          {card.skills.length ? <p className="text-muted-foreground">{`Skills: ${card.skills.map(skill => skill.name).join(', ')}`}</p> : null}
        </>
      )}
    </div>
  )
}

/** Sends the agent one real message, only when asked. Mount it new for each address. */
function ConnectionTest({ url, card }: { url: string; card: AgentCard }) {
  const id = useId()
  const [message, setMessage] = useState(() => card.skills.flatMap(skill => skill.examples ?? []).find(Boolean) ?? 'Hello, how are you?')
  const [sending, setSending] = useState(false)
  const [answer, setAnswer] = useState<{ text: string; bad: boolean; lines: string[] } | null>(null)

  const send = async (event: FormEvent) => {
    event.preventDefault()
    const text = message.trim()
    if (sending || !text) return
    setSending(true)
    setAnswer(null)
    const reply = await inspectA2AConnection({ agent_url: url, probe_text: text }).catch(() => null)
    setSending(false)
    if (!reply) setAnswer({ text: NO_CHECK, bad: true, lines: [] })
    else if (reply.status_code === 200) setAnswer({ text: 'The agent answered.', bad: false, lines: [] })
    else if (reply.status_code === 422) setAnswer({ text: 'The agent did not accept this message. You can still add it.', bad: false, lines: reply.result ?? [] })
    else setAnswer({ text: 'The test failed.', bad: true, lines: reply.result ?? [] })
  }

  return (
    <Collapsible>
      <CollapsibleTrigger className="cursor-pointer text-[13px] text-link underline-offset-[3px] hover:underline max-md:min-h-11">Test connection</CollapsibleTrigger>
      <CollapsibleContent className="pt-3">
        <form onSubmit={event => { void send(event) }} className="flex flex-col gap-1.5">
          <label htmlFor={id} className="text-[13px]">Test message</label>
          <div className="flex gap-2">
            <Input id={id} value={message} maxLength={10_000} autoComplete="off" onChange={event => setMessage(event.target.value)} aria-describedby={`${id}-help`} className={INPUT} />
            <Button type="submit" variant="secondary" size="console" aria-label="Send test message" className={`h-9 ${WAIT}`} aria-disabled={sending || !message.trim()}>
              {sending ? <Loader2 className="animate-spin" aria-hidden="true" /> : null}Send
            </Button>
          </div>
          <p id={`${id}-help`} className="text-[12.5px] text-muted-foreground">This sends the agent a real message.</p>
        </form>
        <div role="status" className="mt-2 text-[13px] wrap-anywhere empty:hidden">
          {answer ? (
            <>
              <p className={answer.bad ? 'text-status-error' : undefined}>{answer.text}</p>
              {answer.lines.map((line, index) => <p key={index} className="text-muted-foreground">{line}</p>)}
            </>
          ) : null}
        </div>
      </CollapsibleContent>
    </Collapsible>
  )
}

/** Looks for agents that run on this computer; Hybro adds what it finds by itself. */
function LocalAgents({ searching, disabled, onSearching, onSearched, onAdded }: {
  searching: boolean
  disabled: boolean
  onSearching: (searching: boolean) => void
  onSearched: () => void
  onAdded: () => void
}) {
  const [result, setResult] = useState<{ text: string; failed: boolean } | null>(null)
  const open = useRef(true)
  useEffect(() => {
    open.current = true
    return () => { open.current = false }
  }, [])

  const search = async () => {
    if (disabled) return
    onSearching(true)
    setResult(null)
    const answer = await discoverLocalAgents().catch(() => null)
    onSearching(false)
    if (!answer) return setResult({ text: "Hybro couldn't look for local agents. Finding them may be switched off in Settings.", failed: true })
    // It also marks agents that stopped.
    onSearched()
    const added = answer.agents_added + answer.agents_reactivated
    if (added) {
      toast.success(`Added ${added} local ${added === 1 ? 'agent' : 'agents'}.`)
      if (open.current) onAdded()
      return
    }
    const { agents_found: known } = answer
    setResult({ text: !known ? 'No agents found on this computer.' : `Hybro already has the ${known === 1 ? 'agent' : `${known} agents`} it found.`, failed: false })
  }

  return (
    <div className="flex flex-col gap-2 border-t pt-4 text-[13px]">
      <div className="flex flex-wrap items-center justify-between gap-2">
        <span className="text-muted-foreground">Does it run on this computer?</span>
        <Button variant="secondary" size="console" className={WAIT} aria-disabled={disabled} onClick={() => { void search() }}>
          {searching ? <Loader2 className="animate-spin" aria-hidden="true" /> : null}Find local agents
        </Button>
      </div>
      <p role="status" className="empty:hidden">{result?.failed === false ? result.text : null}</p>
      {result?.failed ? <p role="alert" className="text-status-error">{result.text}</p> : null}
    </div>
  )
}
