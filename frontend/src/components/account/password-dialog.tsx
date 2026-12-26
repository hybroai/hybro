'use client'

import { useState, type FormEvent } from 'react'
import { Loader2 } from 'lucide-react'
import { FIELD_CLASS, Field, WINDOW_CLASS, noteId } from '@/components/settings/form-rows'
import { PasswordInput } from '@/components/settings/password-input'
import { Button } from '@/components/ui/button'
import { Dialog, DialogContent, DialogDescription, DialogTitle } from '@/components/ui/dialog'
import { accountErrorCode, accountErrorMessage, changePassword } from '@/lib/api/account'
import { cn } from '@/lib/utils'

// The backend's minimum (account.models).
const MIN_LENGTH = 8

const FIELDS = [
  { name: 'now', label: 'Current password', autoComplete: 'current-password' },
  { name: 'next', label: 'New password', autoComplete: 'new-password' },
  { name: 'again', label: 'New password again', autoComplete: 'new-password' },
] as const

type Name = (typeof FIELDS)[number]['name']

/** Mounted only while it is open, so the passwords are gone when it closes. */
export function PasswordDialog({ email, onChanged, onClose, returnFocus }: {
  email: string
  onChanged: () => void
  onClose: () => void
  returnFocus: () => void
}) {
  const [values, setValues] = useState<Record<Name, string>>({ now: '', next: '', again: '' })
  const [errors, setErrors] = useState<Partial<Record<Name | 'form', string>>>({})
  const [saving, setSaving] = useState(false)

  async function submit(event: FormEvent) {
    event.preventDefault()
    if (saving) return
    const wrong = {
      now: values.now ? undefined : 'Enter your current password.',
      next: values.next.length < MIN_LENGTH ? `The new password needs at least ${MIN_LENGTH} characters.` : undefined,
      again: values.again === values.next ? undefined : 'The two new passwords are not the same.',
    }
    setErrors(wrong)
    if (wrong.now || wrong.next || wrong.again) return
    setSaving(true)
    try {
      await changePassword({ current_password: values.now, new_password: values.next })
      onChanged()
    } catch (failure) {
      // The backend answers with the sentence of the sign-in page, which speaks of an email too.
      setErrors(accountErrorCode(failure) === 'invalid_credentials'
        ? { now: 'This is not your current password.' }
        : { form: accountErrorMessage(failure, 'The password could not be changed. Try again.') })
      setSaving(false)
    }
  }

  return (
    <Dialog open onOpenChange={open => { if (!open && !saving) onClose() }}>
      <DialogContent className={WINDOW_CLASS} onCloseAutoFocus={event => { event.preventDefault(); returnFocus() }}>
        <DialogTitle>Change password</DialogTitle>
        <form noValidate onSubmit={submit} className="flex flex-col gap-[18px]">
          <DialogDescription className="text-[13px]">This signs out every other browser.</DialogDescription>
          {/* For password managers. */}
          <input type="text" name="username" autoComplete="username" value={email} readOnly tabIndex={-1} aria-hidden="true" className="sr-only" />
          {FIELDS.map(({ name, label, autoComplete }) => (
            <Field key={name} id={`password-${name}`} label={label} error={errors[name]}>
              <PasswordInput
                id={`password-${name}`}
                autoComplete={autoComplete}
                className={cn(FIELD_CLASS, 'pr-10')}
                aria-invalid={errors[name] !== undefined || undefined}
                aria-describedby={noteId(`password-${name}`)}
                value={values[name]}
                onChange={event => setValues({ ...values, [name]: event.target.value })}
              />
            </Field>
          ))}
          {errors.form ? <p role="alert" className="text-[13px] text-status-error">{errors.form}</p> : null}
          <p className="text-[13px] text-muted-foreground">
            Forgot your current password? Run <code>hybro owner reset-password</code> on the computer that runs Hybro.
          </p>
          <div className="flex flex-wrap justify-end gap-2">
            <Button type="button" variant="secondary" size="console" aria-disabled={saving} onClick={() => { if (!saving) onClose() }}>Cancel</Button>
            <Button type="submit" size="console" aria-disabled={saving}>
              {saving ? <Loader2 className="animate-spin" aria-hidden="true" /> : null}
              Change password
            </Button>
          </div>
        </form>
      </DialogContent>
    </Dialog>
  )
}
