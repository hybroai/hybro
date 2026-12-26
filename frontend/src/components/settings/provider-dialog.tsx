'use client'

import { useEffect, useRef, useState, type FormEvent, type ReactNode } from 'react'
import { useQueryClient } from '@tanstack/react-query'
import { ExternalLink, Loader2 } from 'lucide-react'
import { FIELD_CLASS, Field, noteId } from '@/components/settings/form-rows'
import { Button } from '@/components/ui/button'
import { Dialog, DialogContent, DialogDescription, DialogTitle } from '@/components/ui/dialog'
import { Input } from '@/components/ui/input'
import { Select } from '@/components/ui/native-select'
import { useChatGptLogin } from '@/hooks/useChatGptLogin'
import { setupStatusQueryKey, useSetupModels } from '@/hooks/useSetupStatus'
import { confirmSave, saveApiKey, saveOAuthModels, setupErrorMessage, type AuthMethod, type ProviderId, type SetupStatus } from '@/lib/api/setup'
import { isSignInExpired } from '@/lib/setup-notice'
import { cn } from '@/lib/utils'

interface Card<T extends string> { value: T; label: string; note: string }

const PROVIDERS: Card<ProviderId>[] = [
  { value: 'openai', label: 'OpenAI', note: 'ChatGPT account or API key' },
  { value: 'anthropic', label: 'Anthropic', note: 'API key' },
  { value: 'deepseek', label: 'DeepSeek', note: 'API key' },
]
const METHODS: Card<AuthMethod>[] = [
  { value: 'oauth', label: 'ChatGPT account', note: 'Uses your ChatGPT plan' },
  { value: 'api_key', label: 'API key', note: 'Billed by usage' },
]

export function providerName(id: ProviderId): string {
  return PROVIDERS.find(({ value }) => value === id)?.label ?? id
}

function Cards<T extends string>({ label, cards, value, onChange, className }: {
  label: string
  cards: Card<T>[]
  value: T
  onChange: (value: T) => void
  className: string
}) {
  return (
    <div role="radiogroup" aria-label={label} className={cn('grid gap-2 max-[1000px]:grid-cols-1', className)}>
      {cards.map(card => (
        <label
          key={card.value}
          className={cn(
            'relative flex cursor-pointer flex-col gap-0.5 rounded-[9px] bg-muted px-3.5 py-3 text-[13px] outline-offset-2 outline-ring hover:bg-accent has-[:focus-visible]:outline-2',
            card.value === value && 'inset-ring-[1.5px] inset-ring-foreground',
          )}
        >
          <input type="radio" name={label} className="sr-only" checked={card.value === value} onChange={() => onChange(card.value)} />
          <b className="font-medium">{card.label}</b>{' '}
          <span className="text-[12.5px] text-muted-foreground">{card.note}</span>
        </label>
      ))}
    </div>
  )
}

function Problem({ children }: { children: ReactNode }) {
  return children ? <p role="alert" className="text-[13px] text-status-error">{children}</p> : null
}

/** For a Hybro on another computer, where the sign-in tab cannot reach it: the owner pastes the address of that tab. */
function PasteAddress({ open, onSubmit }: { open: boolean; onSubmit: (address: string) => Promise<void> }) {
  const [address, setAddress] = useState('')
  const [sending, setSending] = useState(false)
  const [problem, setProblem] = useState<string | null>(null)

  async function submit(event: FormEvent) {
    event.preventDefault()
    if (sending || !address.trim()) return
    setSending(true)
    setProblem(null)
    try {
      await onSubmit(address.trim())
    } catch (failure) {
      setProblem(setupErrorMessage(failure))
    }
    setSending(false)
  }

  return (
    <details className="text-[13px] text-muted-foreground" open={open || undefined}>
      <summary className="cursor-pointer text-foreground/90">The sign-in tab ended on an error page?</summary>
      <form className="mt-2.5 flex flex-col items-start gap-2.5" onSubmit={submit}>
        <p>This happens when Hybro runs on another machine. Copy the full address from that tab and paste it here.</p>
        <Input
          aria-label="Address from the sign-in tab"
          autoComplete="off"
          placeholder="http://localhost:1455/auth/callback?code=…"
          className={FIELD_CLASS}
          value={address}
          onChange={event => setAddress(event.target.value)}
        />
        <Problem>{problem}</Problem>
        <Button type="submit" variant="secondary" size="console" disabled={!address.trim()} aria-disabled={sending}>
          {sending ? <Loader2 className="animate-spin" aria-hidden="true" /> : null}
          Finish sign-in
        </Button>
      </form>
    </details>
  )
}

/**
 * Changes the provider in two steps, or with `keyOnly` replaces the key in one.
 * Nothing is saved before the last button, so what is in use stays until then.
 * The key lives only in the state of this window.
 */
export function ProviderDialog({ status, keyOnly, onSaved, onClose, returnFocus }: {
  status: SetupStatus
  keyOnly: boolean
  onSaved: (status: SetupStatus, text: string) => void
  onClose: () => void
  returnFocus: () => void
}) {
  const queryClient = useQueryClient()
  const [saving, setSaving] = useState(false)
  const chatGpt = useChatGptLogin({ enabled: !keyOnly, paused: saving })

  // Copied once: a change in another tab must not turn this window, with a key
  // in its field, into the window of another provider.
  const [before] = useState(status)
  const [choice, setChoice] = useState<{ provider: ProviderId; auth: AuthMethod }>(() => (
    chatGpt.active || !before.provider || !before.auth
      ? { provider: 'openai', auth: 'oauth' }
      : { provider: before.provider, auth: before.auth }
  ))
  // Step 2 was asked for. With a ChatGPT account it waits for the sign-in.
  const [wantsModels, setWantsModels] = useState(chatGpt.active)
  const [key, setKey] = useState('')
  const [chosen, setChosen] = useState<{ text?: string; image?: string }>({})
  const [starting, setStarting] = useState(false)
  const [problem, setProblem] = useState<string | null>(null)

  const { provider, auth } = choice
  const name = providerName(provider)
  const oauth = auth === 'oauth'
  const signedIn = chatGpt.login?.state === 'authenticated'
  const view = keyOnly ? 'key'
    : !wantsModels || (oauth && chatGpt.ended && !saving) ? 'choose'
      : !oauth || signedIn || saving ? 'models'
        : 'waiting'

  const offered = useSetupModels(provider, auth, !keyOnly)
  const unchanged = provider === before.provider && auth === before.auth
  const first = (models: string[] = [], used?: string | null) => (unchanged && used && models.includes(used) ? used : models[0] ?? '')
  const text = chosen.text ?? first(offered.data?.text, before.text_model)
  const image = chosen.image ?? (unchanged && !before.image_model ? '' : first(offered.data?.image, before.image_model))

  const title = useRef<HTMLHeadingElement>(null)
  const shown = useRef(view)
  useEffect(() => {
    if (shown.current !== view) title.current?.focus()
    shown.current = view
  }, [view])

  function choose(next: { provider: ProviderId; auth: AuthMethod }) {
    if (starting) return
    setChoice(next)
    setWantsModels(false)
    setChosen({})
    setProblem(null)
    // A key goes only to the provider it was typed for.
    setKey('')
  }

  async function signIn() {
    // Opened inside the click, before the request, so that the browser allows it.
    const tab = window.open('', '_blank')
    if (tab) tab.opener = null
    setStarting(true)
    try {
      const { authorization_url: address } = await chatGpt.start()
      if (tab && address) tab.location.href = address
      else tab?.close()
      setWantsModels(true)
    } catch (failure) {
      tab?.close()
      setProblem(setupErrorMessage(failure))
    }
    setStarting(false)
  }

  async function save() {
    const models = keyOnly
      ? { text_model: before.text_model ?? '', image_model: before.image_model ?? null }
      : { text_model: text, image_model: image || null }
    const isInUse = (now: SetupStatus) => now.state === 'configured' && !isSignInExpired(now)
      && now.provider === provider && now.auth === auth && now.text_model === models.text_model && (now.image_model ?? null) === models.image_model
    // Without a difference to before, the status cannot tell whether the save worked.
    const canTell = !isInUse(queryClient.getQueryData<SetupStatus>(setupStatusQueryKey) ?? before)
    setSaving(true)
    try {
      const next = await confirmSave(async () => (await (oauth
        ? saveOAuthModels({ login_id: chatGpt.login?.login_id ?? null, ...models })
        : saveApiKey({ provider, api_key: key.trim(), ...models }))).status, now => canTell && isInUse(now))
      chatGpt.forget()
      onSaved(next, keyOnly ? 'Key replaced.' : `Hybro uses ${name} now.`)
    } catch (failure) {
      setProblem(setupErrorMessage(failure))
      setSaving(false)
      void queryClient.invalidateQueries({ queryKey: setupStatusQueryKey })
    }
  }

  const busy = saving || starting
  const canSave = view === 'key' || text !== ''

  function submit(event: FormEvent) {
    event.preventDefault()
    if (busy || (view === 'models' && !canSave)) return
    setProblem(null)
    if (view === 'choose' && oauth && !signedIn) return void signIn()
    if (view !== 'models' && !oauth && !key.trim()) return setProblem('Paste the key.')
    if (view === 'choose') setWantsModels(true)
    else void save()
  }

  const keyField = (
    <Field
      id="provider-key"
      label={`${name} API key`}
      error={problem}
      help="Stored on this machine only, and never shown again."
    >
      <Input
        id="provider-key"
        type="password"
        autoComplete="off"
        className={FIELD_CLASS}
        aria-describedby={noteId('provider-key')}
        aria-invalid={problem !== null || undefined}
        value={key}
        onChange={event => setKey(event.target.value)}
      />
    </Field>
  )
  const mainLabel = view === 'key' ? 'Save key' : view === 'models' ? `Use ${name}` : oauth && !signedIn ? 'Sign in with ChatGPT' : 'Continue'
  const buttons = (
    <div className="flex flex-wrap items-center justify-end gap-2">
      {saving ? <span role="status" className="mr-auto text-[13px] text-muted-foreground">Saving…</span> : null}
      {view === 'models' ? (
        <Button type="button" variant="secondary" size="console" aria-disabled={busy} onClick={() => {
          if (busy) return
          setWantsModels(false)
          setProblem(null)
        }}>
          Back
        </Button>
      ) : null}
      <Button type="button" variant="secondary" size="console" aria-disabled={busy} onClick={() => {
        if (busy) return
        chatGpt.cancel()
        onClose()
      }}>
        Cancel
      </Button>
      {view === 'waiting' ? null : (
        <Button type="submit" size="console" disabled={!canSave && view === 'models'} aria-disabled={busy}>
          {busy ? <Loader2 className="animate-spin" aria-hidden="true" /> : null}
          {mainLabel}
        </Button>
      )}
    </div>
  )

  return (
    <Dialog open onOpenChange={open => { if (!open && !saving) onClose() }}>
      <DialogContent
        className="max-h-[calc(100dvh-24px)] overflow-y-auto px-5 pt-[18px] pb-5 sm:max-w-[520px]"
        onOpenAutoFocus={event => {
          event.preventDefault()
          const content = event.currentTarget as HTMLElement
          ;(content.querySelector<HTMLElement>('input:checked, input[type=password]') ?? title.current)?.focus()
        }}
        onCloseAutoFocus={event => {
          event.preventDefault()
          returnFocus()
        }}
        // Without a description Radix wants this to be said.
        {...(keyOnly ? { 'aria-describedby': undefined } : {})}
      >
        <DialogTitle ref={title} tabIndex={-1} className="outline-none">
          {view === 'key' ? `Replace the ${name} key` : view === 'models' ? 'Choose the models' : before.provider ? 'Change provider' : 'Connect a provider'}
        </DialogTitle>

        {view === 'waiting' ? (
          <div className="flex flex-col gap-[18px]">
            <DialogDescription role="status" className="flex items-start gap-2.5 text-[13px]">
              <Loader2 className="mt-0.5 size-4 shrink-0 animate-spin text-status-running" aria-hidden="true" />
              Waiting for you to finish signing in on chatgpt.com. You can close this window: open it again to go on.
            </DialogDescription>
            {chatGpt.login?.authorization_url ? (
              <a href={chatGpt.login.authorization_url} target="_blank" rel="noopener noreferrer" className="inline-flex items-center gap-1.5 text-[13px] text-link hover:underline">
                No new tab? Open the sign-in page<ExternalLink className="size-3.5" aria-hidden="true" />
              </a>
            ) : null}
            {chatGpt.unread ? <Problem>{setupErrorMessage(null)}</Problem> : null}
            {chatGpt.login ? <PasteAddress open={!chatGpt.login.listener} onSubmit={chatGpt.complete} /> : null}
            {buttons}
          </div>
        ) : (
          <form onSubmit={submit} className="flex flex-col gap-[18px]">
            {view === 'choose' ? (
              <>
                <DialogDescription className="text-[13px]">
                  Step 1 of 2. {before.provider ? `${providerName(before.provider)} stays in use until you finish.` : 'Next, you choose the models.'}
                </DialogDescription>
                <Cards
                  label="Provider"
                  cards={PROVIDERS}
                  value={provider}
                  className="grid-cols-3"
                  onChange={next => choose({ provider: next, auth: next === 'openai' ? 'oauth' : 'api_key' })}
                />
                {provider === 'openai' ? (
                  <div className="flex flex-col gap-2">
                    <span aria-hidden="true" className="text-[13px] text-foreground/90">How to connect</span>
                    <Cards label="How to connect" cards={METHODS} value={auth} className="grid-cols-2" onChange={next => choose({ provider, auth: next })} />
                  </div>
                ) : null}
                {oauth ? (
                  <>
                    {signedIn ? null : <p className="text-[13px] text-muted-foreground">This opens chatgpt.com in a new tab. Come back here when you finish.</p>}
                    <Problem>{problem ?? chatGpt.ended}</Problem>
                  </>
                ) : keyField}
              </>
            ) : view === 'key' ? keyField : (
              <>
                <DialogDescription className="text-[13px]">Step 2 of 2. You can change the models later.</DialogDescription>
                {offered.data ? (
                  <>
                    <Field id="provider-text" label="Text model" help="Used by Chat and the text agents.">
                      <Select id="provider-text" aria-describedby={noteId('provider-text')} value={text} locked={saving} onChange={event => setChosen({ ...chosen, text: event.target.value })}>
                        {offered.data.text.map(model => <option key={model} value={model}>{model}</option>)}
                      </Select>
                    </Field>
                    {offered.data.image.length ? (
                      <Field id="provider-image" label="Image model" help="Used by the Image Generator agent.">
                        <Select id="provider-image" aria-describedby={noteId('provider-image')} value={image} locked={saving} onChange={event => setChosen({ ...chosen, image: event.target.value })}>
                          {offered.data.image.map(model => <option key={model} value={model}>{model}</option>)}
                          <option value="">None</option>
                        </Select>
                      </Field>
                    ) : <p className="text-[13px] text-muted-foreground">Images need an OpenAI API key, so the Image Generator agent stays off.</p>}
                  </>
                ) : offered.isError ? (
                  <div role="alert" className="flex items-center gap-3 text-[13px] text-status-error">
                    The models couldn&apos;t load.
                    <Button type="button" variant="secondary" size="console" onClick={() => void offered.refetch()}>Retry</Button>
                  </div>
                ) : <p role="status" className="text-[13px] text-muted-foreground">Loading…</p>}
                <Problem>{problem}</Problem>
              </>
            )}
            {buttons}
          </form>
        )}
      </DialogContent>
    </Dialog>
  )
}
