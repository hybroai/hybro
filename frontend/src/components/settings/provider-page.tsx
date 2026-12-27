'use client'

import { useRef, useState, type MouseEvent } from 'react'
import { useQueryClient } from '@tanstack/react-query'
import { toast } from 'sonner'
import { Field, FormGroup2, noteId } from '@/components/settings/form-rows'
import { ProviderDialog, providerName } from '@/components/settings/provider-dialog'
import { NoticeBanner } from '@/components/setup/setup-banner'
import { StatusIndicator } from '@/components/status-indicator'
import { Button, ButtonRow } from '@/components/ui/button'
import { Select } from '@/components/ui/native-select'
import { AGENT_CATALOG_KEY } from '@/hooks/room/useAgentCatalog'
import { instanceSettingsQueryKey } from '@/hooks/useInstanceSettings'
import { setupStatusQueryKey, useSetupModels, useSetupStatus } from '@/hooks/useSetupStatus'
import {
  IMAGE_SIZES, confirmSave, getSetupStatus, saveApiKey, saveImageSize, saveOAuthModels, setupErrorMessage,
  type AuthMethod, type ImageSize, type ProviderId, type SetupStatus,
} from '@/lib/api/setup'
import { isSignInExpired, setupNotice } from '@/lib/setup-notice'
import type { StatusView } from '@/lib/status'

const SIZE_LABELS: Record<ImageSize, string> = {
  '1024x1024': '1024 × 1024', '1536x1024': '1536 × 1024', '1024x1536': '1024 × 1536', auto: 'Auto',
}

/** A status that has a provider. */
type InUse = SetupStatus & { provider: ProviderId; auth: AuthMethod }
const inUse = (status: SetupStatus): status is InUse => status.state !== 'unconfigured' && Boolean(status.provider && status.auth)

type Setting = 'text_model' | 'image_model' | 'image_size'

function providerState(status: InUse): StatusView {
  if (isSignInExpired(status)) return { label: 'Sign-in expired', tone: 'failed' }
  if (status.state !== 'configured') return { label: 'Key needed', tone: 'waiting' }
  return { label: status.auth === 'oauth' ? 'Connected with a ChatGPT account' : 'Connected with an API key', tone: 'done' }
}

/** The models in use. A choice is saved at once, one at a time. */
function ModelFields({ status, onSaved }: { status: InUse; onSaved: (status: SetupStatus, text: string) => Promise<void> }) {
  const queryClient = useQueryClient()
  const offered = useSetupModels(status.provider, status.auth)
  // The choice that is being saved, or the last one that failed.
  const [change, setChange] = useState<{ setting: Setting; value: string; error?: string } | null>(null)
  const saving = change !== null && !change.error

  async function save(setting: Setting, value: string) {
    setChange({ setting, value })
    const next: InUse = { ...status, [setting]: value || null }
    const models = { text_model: next.text_model ?? '', image_model: next.image_model ?? null }
    const request = async (): Promise<SetupStatus> => {
      if (setting === 'image_size') {
        await saveImageSize(next.image_size)
        return getSetupStatus()
      }
      if (status.auth === 'oauth') return (await saveOAuthModels({ login_id: null, ...models })).status
      return (await saveApiKey({ provider: status.provider, api_key: null, ...models })).status
    }
    try {
      const saved = await confirmSave(request, now => (now[setting] ?? null) === next[setting])
      await onSaved(saved, setting === 'image_size' ? 'Saved. Restart Hybro to use it.' : 'Saved. It applies right away.')
      setChange(null)
    } catch (failure) {
      setChange({ setting, value, error: setupErrorMessage(failure) })
      void queryClient.invalidateQueries({ queryKey: setupStatusQueryKey })
    }
  }

  const field = (setting: Setting, label: string, help: string, options: { value: string; label: string }[]) => {
    const changed = change?.setting === setting ? change : null
    const value = changed && saving ? changed.value : status[setting] ?? ''
    // The value in use is always a choice, also while the list loads.
    const all = options.some(option => option.value === value) ? options : [{ value, label: value }, ...options]
    return (
      <Field id={setting} label={label} error={changed?.error} help={changed && saving ? <span role="status">Saving…</span> : help}>
        <Select id={setting} aria-describedby={noteId(setting)} value={value} locked={saving} onChange={event => void save(setting, event.target.value)}>
          {all.map(option => <option key={option.value} value={option.value}>{option.label}</option>)}
        </Select>
      </Field>
    )
  }
  const plain = (models: string[] = []) => models.map(model => ({ value: model, label: model }))
  const hasImages = offered.data ? offered.data.image.length > 0 : Boolean(status.image_model)

  return (
    <>
      {field('text_model', 'Text model', 'Used by Chat and the text agents. Applies right away.', plain(offered.data?.text))}
      {offered.isError ? (
        <p role="alert" className="flex items-center gap-3 text-[13px] text-status-error">
          The models couldn&apos;t load.
          <Button variant="secondary" size="console" onClick={() => void offered.refetch()}>Retry</Button>
        </p>
      ) : null}
      {hasImages ? (
        <>
          {field('image_model', 'Image model', 'Used by the Image Generator agent. Applies right away.', [...plain(offered.data?.image), { value: '', label: 'None' }])}
          {field('image_size', 'Image size', 'Applies after a restart.', IMAGE_SIZES.map(size => ({ value: size, label: SIZE_LABELS[size] })))}
        </>
      ) : offered.data ? (
        <div className="flex flex-col gap-1.5">
          <span className="text-[13px] text-foreground/90">Image model</span>
          <p className="text-[12.5px] text-muted-foreground">Images need an OpenAI API key, so the Image Generator agent is off.</p>
        </div>
      ) : null}
    </>
  )
}

/** The model provider in use, its models, and the window that changes it. */
export function ProviderPage() {
  const queryClient = useQueryClient()
  const query = useSetupStatus()
  const status = query.data
  const [open, setOpen] = useState<'steps' | 'key' | null>(null)
  // The model fields start afresh after a change in the window, without an old error.
  const [changes, setChanges] = useState(0)
  const opener = useRef<HTMLElement | null>(null)
  const changeButton = useRef<HTMLButtonElement>(null)

  if (!status) {
    if (query.isPending) return <p className="text-sm text-muted-foreground">Loading…</p>
    return (
      <div role="alert" className="flex flex-col items-start gap-3 text-sm">
        {setupErrorMessage(query.error)}
        <Button variant="secondary" size="console" onClick={() => void query.refetch()}>Try again</Button>
      </div>
    )
  }

  async function saved(next: SetupStatus, text: string) {
    // A status that was asked for before the save must not overwrite the new one.
    await queryClient.cancelQueries({ queryKey: setupStatusQueryKey })
    queryClient.setQueryData(setupStatusQueryKey, next)
    // A provider switches the agents that come with Hybro on and off, and an image size waits for a restart.
    void queryClient.invalidateQueries({ queryKey: AGENT_CATALOG_KEY })
    void queryClient.invalidateQueries({ queryKey: instanceSettingsQueryKey })
    toast.success(text)
  }

  const openWindow = (what: 'steps' | 'key') => (event: MouseEvent<HTMLButtonElement>) => {
    opener.current = event.currentTarget
    setOpen(what)
  }
  const notice = setupNotice(status)
  // A new sign-in or key repairs these, but not a broken settings file.
  const main = inUse(status) && providerState(status).tone !== 'done' ? 'default' : 'secondary'

  return (
    <>
      {inUse(status) ? (
        <>
          {notice ? <div className="max-w-[880px]"><NoticeBanner tone={notice.tone} title={notice.title} body={notice.message} /></div> : null}
          <div>
            <FormGroup2 title="Provider" help="Your own agents do not need it.">
              <div className="flex min-h-9 flex-wrap items-center justify-between gap-3.5">
                <div className="flex flex-col items-start gap-1">
                  <b className="text-sm font-medium">{providerName(status.provider)}</b>
                  <StatusIndicator view={providerState(status)} className="gap-[7px] text-[13px]" />
                </div>
                <ButtonRow className="justify-start">
                  {status.auth === 'oauth'
                    ? <Button variant={main} size="console" onClick={openWindow('steps')}>Sign in again</Button>
                    : <Button variant={main} size="console" onClick={openWindow('key')}>Replace key</Button>}
                  <Button ref={changeButton} variant="secondary" size="console" onClick={openWindow('steps')}>Change provider</Button>
                </ButtonRow>
              </div>
            </FormGroup2>
            <FormGroup2 title="Models"><ModelFields key={`${status.provider}/${status.auth}/${changes}`} status={status} onSaved={saved} /></FormGroup2>
          </div>
        </>
      ) : (
        <div className="flex max-w-[880px] flex-col items-start gap-3 rounded-xl bg-card px-6 py-[22px]">
          <h2 className="text-[15px] font-medium">No provider yet</h2>
          <p className="text-[13px] text-muted-foreground">Chat and most agents that come with Hybro wait for one. Your own agents work without one.</p>
          <Button size="console" onClick={openWindow('steps')}>Connect a provider</Button>
        </div>
      )}
      {open ? (
        <ProviderDialog
          status={status}
          keyOnly={open === 'key'}
          onClose={() => setOpen(null)}
          onSaved={async (next, text) => {
            opener.current = null
            await saved(next, text)
            setChanges(count => count + 1)
            setOpen(null)
          }}
          returnFocus={() => (opener.current?.isConnected ? opener.current : changeButton.current)?.focus()}
        />
      ) : null}
    </>
  )
}
