'use client'

import { useId, useRef, useState, type ReactNode, type RefObject } from 'react'
import { useMutation, useQueryClient } from '@tanstack/react-query'
import { ChevronDown, ChevronRight, Loader2 } from 'lucide-react'
import { toast } from 'sonner'
import { FIELD_CLASS, Field, FormGroup2, noteId } from '@/components/settings/form-rows'
import { SettingsNotice } from '@/components/settings/settings-notice'
import { SettingsPage, SettingsQueryState } from '@/components/settings/settings-page'
import {
  AlertDialog, AlertDialogAction, AlertDialogCancel, AlertDialogContent, AlertDialogDescription, AlertDialogFooter, AlertDialogHeader, AlertDialogTitle,
} from '@/components/ui/alert-dialog'
import { Button } from '@/components/ui/button'
import { Input } from '@/components/ui/input'
import { Select } from '@/components/ui/native-select'
import { Switch } from '@/components/ui/switch'
import { instanceSettingsQueryKey, isRestarting, useInstanceSettings, useRestartServices, useRestartStarting } from '@/hooks/useInstanceSettings'
import { useLeaveGuard } from '@/hooks/useLeaveGuard'
import { saveSettings, settingsError, settingsErrorMessage, type FieldValue, type SettingsField } from '@/lib/api/settings'
import { formatValue, isDefault, pendingChanges, shownFields, toDraft, type DraftValue } from '@/lib/instance-settings'
import { cn } from '@/lib/utils'

/** The save bar names this many changes, then only counts. */
const NAMED_CHANGES = 3

const plural = (count: number, one: string, many: string) => `${count} ${count === 1 ? one : many}`

/** `draft` is what the page holds unsaved: `undefined` for nothing, `null` for "back to the default". */
function FieldRow({ field, draft, error, disabled, onChange }: {
  field: SettingsField
  draft: DraftValue | undefined
  error: string | undefined
  disabled: boolean
  onChange: (value: DraftValue) => void
}) {
  const id = useId()
  const shown = draft === undefined ? toDraft(field) : draft === null ? toDraft(field, field.default) : draft
  const control = {
    id,
    'aria-invalid': error !== undefined || undefined,
    'aria-describedby': error || field.description ? noteId(id) : undefined,
    // The save bar must not cover the field that the keyboard goes to.
    className: 'scroll-mb-32',
  }

  if (field.kind === 'boolean') {
    return (
      <div className="flex items-center justify-between gap-4">
        <div className="min-w-0">
          <label htmlFor={id} className="block text-[13px] text-foreground/90">{field.label}</label>
          <p id={noteId(id)} role={error ? 'alert' : undefined} className={cn('text-[12.5px]', error ? 'text-status-error' : 'text-muted-foreground')}>
            {error ?? field.description}
          </p>
        </div>
        <Switch {...control} checked={shown === true} disabled={disabled} onCheckedChange={onChange} />
      </div>
    )
  }

  // What an empty input stands for: the stored value, or once edited the default.
  const empty = draft === undefined ? field.value : field.default
  return (
    <div className="flex flex-col gap-1.5">
      <Field id={id} label={field.label} help={field.description} error={error}>
        {field.kind === 'enum' ? (
          <Select {...control} value={String(shown)} locked={disabled} onChange={event => onChange(event.target.value)}>
            {field.options?.map(option => <option key={option} value={option}>{option}</option>)}
          </Select>
        ) : (
          <Input
            {...control}
            className={cn(FIELD_CLASS, control.className)}
            type="text"
            inputMode={field.kind === 'url' ? 'url' : field.kind === 'integer' ? 'numeric' : 'decimal'}
            placeholder={field.nullable ? (empty === null ? 'None' : String(empty)) : undefined}
            value={String(shown)}
            disabled={disabled}
            onChange={event => onChange(event.target.value)}
          />
        )}
      </Field>
      {isDefault(field, draft) ? null : (
        <p className="flex items-center gap-2.5 text-[12.5px] text-muted-foreground">
          Default: {formatValue(field, field.default)}
          <button
            type="button"
            aria-label={`Reset ${field.label}`}
            disabled={disabled}
            className="cursor-pointer text-[13px] text-link underline-offset-3 hover:underline disabled:cursor-not-allowed disabled:opacity-50 max-md:min-h-11"
            onClick={() => {
              onChange(null)
              // This button goes away.
              document.getElementById(id)?.focus()
            }}
          >
            Reset
          </button>
        </p>
      )}
    </div>
  )
}

/** Asks before unsaved changes are lost. */
function LeaveQuestion({ changes, title }: { changes: number; title: RefObject<HTMLElement | null> }) {
  const [leave, stay] = useLeaveGuard(changes > 0)
  // Nothing opens this window, so Radix does not know where the focus came from.
  const focusedBefore = useRef<HTMLElement>(null)
  return (
    <AlertDialog open={leave !== null} onOpenChange={open => { if (!open) stay() }}>
      <AlertDialogContent
        onOpenAutoFocus={() => { focusedBefore.current = document.activeElement as HTMLElement | null }}
        onCloseAutoFocus={() => {
          // A link in a menu is gone by now, and Safari gives a clicked link no focus.
          const before = focusedBefore.current
          const target = before?.isConnected && before !== document.body ? before : title.current
          target?.focus({ preventScroll: true })
        }}
      >
        <AlertDialogHeader>
          <AlertDialogTitle>Leave without saving?</AlertDialogTitle>
          <AlertDialogDescription>
            Your {changes === 1 ? 'change on this page is' : `${changes} changes on this page are`} not saved.
          </AlertDialogDescription>
        </AlertDialogHeader>
        <AlertDialogFooter>
          <AlertDialogCancel>Stay</AlertDialogCancel>
          <AlertDialogAction onClick={() => leave?.()}>Leave</AlertDialogAction>
        </AlertDialogFooter>
      </AlertDialogContent>
    </AlertDialog>
  )
}

/** The settings of this Hybro. The backend names, groups and explains them. */
export function GeneralPage() {
  const queryClient = useQueryClient()
  const settings = useInstanceSettings()
  const restart = useRestartServices()
  const restartStarting = useRestartStarting()
  const [drafts, setDrafts] = useState<Record<string, DraftValue>>({})
  // The revision the drafts were made against; a save sends it, so a newer file is a conflict, not an overwrite.
  const [baseRevision, setBaseRevision] = useState<string | null>(null)
  const [serverErrors, setServerErrors] = useState<Record<string, string>>({})
  const [conflict, setConflict] = useState(false)
  const [advancedOpen, setAdvancedOpen] = useState(false)
  const title = useRef<HTMLHeadingElement>(null)

  const clearDrafts = () => {
    setDrafts({})
    setBaseRevision(null)
    setServerErrors({})
    // The save bar goes away, and the focus with it. The page stays where it is.
    title.current?.focus({ preventScroll: true })
  }

  const save = useMutation({
    mutationFn: ({ revision, values }: { revision: string; values: Record<string, FieldValue>; restart: boolean }) => saveSettings(revision, values),
    // A view fetched before the save must not overwrite the saved one.
    onMutate: () => queryClient.cancelQueries({ queryKey: instanceSettingsQueryKey }),
    onSuccess: async (saved, variables) => {
      await queryClient.cancelQueries({ queryKey: instanceSettingsQueryKey })
      queryClient.setQueryData(instanceSettingsQueryKey, saved.settings)
      clearDrafts()
      setConflict(false)
      if (variables.restart) restart.mutate()
      else toast.success(saved.restart_required ? 'Saved. Restart Hybro to use it.' : 'Saved.')
    },
    onError: error => {
      const failure = settingsError(error)
      if (failure?.code === 'revision_conflict') {
        setConflict(true)
        return
      }
      if (failure?.code === 'config_invalid') {
        // The view then reports the file error and turns the form read-only.
        void queryClient.invalidateQueries({ queryKey: instanceSettingsQueryKey })
      }
      const known = new Set(settings.data?.fields.map(field => field.key))
      const items = failure?.errors ?? []
      const onRows = items.filter(item => item.field !== null && known.has(item.field))
      const elsewhere = items.filter(item => !onRows.includes(item)).map(item => item.message)
      setServerErrors(Object.fromEntries(onRows.map(item => [item.field, item.message])))
      if (elsewhere.length) toast.error(elsewhere.join(' '))
      else if (!onRows.length) toast.error(settingsErrorMessage(error))
    },
  })

  const page = (content: ReactNode) => (
    <SettingsPage title="General" description="How Hybro runs on this machine." titleRef={title}>{content}</SettingsPage>
  )
  const view = settings.data
  if (!view) return page(<SettingsQueryState query={settings} />)

  const changes = pendingChanges(view.fields, drafts)
  const errors = { ...serverErrors, ...changes.errors }
  const errorCount = Object.keys(errors).length
  const readOnly = view.config_error !== null || view.revision === null || isRestarting(view) || restartStarting || save.isPending

  const edit = (key: string, value: DraftValue) => {
    // Drafts that no longer differ from the saved values are dropped, so a new edit starts from the current revision.
    const editing = changes.keys.length > 0
    setBaseRevision(editing ? baseRevision ?? view.revision : view.revision)
    setDrafts(current => ({ ...(editing ? current : {}), [key]: value }))
    // The repair of a refused field can be in another field, so any edit opens the save again.
    setServerErrors({})
  }
  const submit = (withRestart: boolean) => {
    const revision = baseRevision ?? view.revision
    if (revision === null || readOnly || errorCount) return
    save.mutate({ revision, values: changes.values, restart: withRestart })
  }
  const loadNewValues = async () => {
    const result = await settings.refetch()
    if (result.isError) {
      toast.error(settingsErrorMessage(result.error))
      return
    }
    clearDrafts()
    setConflict(false)
  }

  const fields = shownFields(view.fields, drafts, [...Object.keys(drafts), ...Object.keys(errors)])
  const row = (field: SettingsField) => (
    <FieldRow
      key={field.key}
      field={field}
      draft={drafts[field.key]}
      error={errors[field.key]}
      disabled={readOnly}
      onChange={value => edit(field.key, value)}
    />
  )
  const basicGroups = view.groups
    .map(group => ({ ...group, fields: fields.filter(field => field.group === group.id && field.level === 'basic') }))
    .filter(group => group.fields.length)
  const advanced = fields.filter(field => field.level === 'advanced')
  // A changed or invalid advanced field keeps the group open, so the toggle is off until that is resolved.
  const advancedForced = advanced.some(field => changes.keys.includes(field.key) || errors[field.key])
  const advancedShown = advancedOpen || advancedForced
  const AdvancedIcon = advancedShown ? ChevronDown : ChevronRight

  const changed = view.fields.filter(field => changes.keys.includes(field.key))
  const withRestart = view.restart.available && changes.restartKeys.length > 0
  const saveButton = (label: string, restartToo: boolean, main: boolean) => (
    <Button
      size="console"
      variant={main ? 'default' : 'secondary'}
      aria-disabled={readOnly || errorCount > 0 || undefined}
      className="aria-disabled:cursor-not-allowed aria-disabled:opacity-50"
      onClick={() => submit(restartToo)}
    >
      {save.isPending && save.variables.restart === restartToo ? <Loader2 className="animate-spin" aria-hidden="true" /> : null}
      {label}
    </Button>
  )

  return page(
    <>
      {view.config_error ? (
        <SettingsNotice tone="error" role="alert" title="config.json has an error">
          {view.config_error} Fix the file, then reload this page.
        </SettingsNotice>
      ) : null}
      {conflict ? (
        <SettingsNotice
          tone="error"
          role="alert"
          title="config.json changed since you opened this page"
          action={<Button variant="secondary" size="console" onClick={() => void loadNewValues()}>Load new values</Button>}
        >
          The file was edited, saved from another tab, or changed by a Model provider image size save. Nothing was saved. Load the new values, then make your changes again.
        </SettingsNotice>
      ) : null}

      <div>
        {basicGroups.map(group => <FormGroup2 key={group.id} title={group.label}>{group.fields.map(row)}</FormGroup2>)}
        {advanced.length ? (
          <FormGroup2 title={(
            <button
              type="button"
              aria-expanded={advancedShown}
              aria-disabled={advancedForced || undefined}
              onClick={() => { if (!advancedForced) setAdvancedOpen(!advancedShown) }}
              className="-my-2.5 flex cursor-pointer items-center gap-[7px] py-2.5 font-medium aria-disabled:cursor-default"
            >
              <AdvancedIcon className="size-3.5 text-muted-foreground" aria-hidden="true" />
              Advanced
            </button>
          )}>
            {advancedShown ? advanced.map(row) : null}
          </FormGroup2>
        ) : null}
      </div>

      {changed.length ? (
        <section
          aria-label="Unsaved changes"
          className="sticky bottom-[calc(var(--cookie-banner-height,0px)+16px)] z-10 flex max-w-[880px] items-center gap-2 rounded-[10px] bg-popover py-2.5 pr-2.5 pl-[18px] text-[13.5px] shadow-2xl max-md:flex-wrap"
        >
          <div className="min-w-0 flex-1 max-md:basis-full" aria-live="polite">
            {errorCount ? <p className="text-status-error">{plural(errorCount, 'setting needs', 'settings need')} fixing before saving.</p> : (
              <>
                {changed.slice(0, NAMED_CHANGES).map(field => (
                  <p key={field.key} className="truncate">
                    {field.label}: {formatValue(field, field.value)} → {formatValue(field, changes.values[field.key] ?? field.default)}
                  </p>
                ))}
                {changed.length > NAMED_CHANGES ? <p className="text-[13px] text-muted-foreground">and {changed.length - NAMED_CHANGES} more</p> : null}
              </>
            )}
          </div>
          <Button variant="secondary" size="console" disabled={save.isPending} onClick={clearDrafts}>Discard</Button>
          {withRestart ? <>{saveButton('Save', false, false)}{saveButton('Save and restart', true, true)}</> : saveButton('Save', false, true)}
        </section>
      ) : null}
      <LeaveQuestion changes={changed.length} title={title} />
    </>,
  )
}
