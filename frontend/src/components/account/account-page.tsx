'use client'

import { useRef, useState, type FormEvent } from 'react'
import { useQueryClient } from '@tanstack/react-query'
import { Loader2 } from 'lucide-react'
import { toast } from 'sonner'
import { PasswordDialog } from '@/components/account/password-dialog'
import { SignedInBrowsers, browsersQueryKey } from '@/components/account/signed-in-browsers'
import { PageHeader } from '@/components/page-header'
import { FIELD_CLASS, Field, FormGroup2, noteId } from '@/components/settings/form-rows'
import { Button } from '@/components/ui/button'
import { Input } from '@/components/ui/input'
import { accountErrorMessage, updateProfile } from '@/lib/api/account'
import { useAuthRefresh, useUser, type AuthUser } from '@/lib/auth'

// The backend checks the same (account.models).
const EMAIL = /^[^@\s]+@[^@\s]+\.[^@\s]+$/

function ProfileForm({ user }: { user: AuthUser }) {
  const refresh = useAuthRefresh()
  const [name, setName] = useState(user.fullName)
  const [email, setEmail] = useState(user.primaryEmailAddress.emailAddress)
  const [errors, setErrors] = useState<{ name?: string; email?: string; form?: string }>({})
  const [saving, setSaving] = useState(false)
  const changed = name !== user.fullName || email !== user.primaryEmailAddress.emailAddress

  async function save(event: FormEvent) {
    event.preventDefault()
    if (!changed || saving) return
    const next = { name: name.trim(), email: email.trim() }
    const wrong = {
      name: next.name ? undefined : 'Enter a name.',
      email: EMAIL.test(next.email) ? undefined : 'Enter an email address, such as you@example.com.',
    }
    setErrors(wrong)
    if (wrong.name || wrong.email) return
    setName(next.name)
    setEmail(next.email)
    setSaving(true)
    try {
      await updateProfile(next)
      await refresh()
      toast.success('Saved.')
    } catch (failure) {
      setErrors({ form: accountErrorMessage(failure, 'Your profile could not be saved. Try again.') })
    }
    setSaving(false)
  }

  return (
    <form noValidate onSubmit={save} className="flex flex-col gap-[18px]">
      <Field id="name" label="Name" error={errors.name}>
        <Input
          id="name" autoComplete="name" maxLength={200} className={FIELD_CLASS} readOnly={saving}
          aria-invalid={errors.name !== undefined || undefined} aria-describedby={noteId('name')}
          value={name} onChange={event => { setName(event.target.value); setErrors({}) }}
        />
      </Field>
      <Field id="email" label="Email" error={errors.email} help="You sign in with this email.">
        <Input
          id="email" type="email" autoComplete="email" className={FIELD_CLASS} readOnly={saving}
          aria-invalid={errors.email !== undefined || undefined} aria-describedby={noteId('email')}
          value={email} onChange={event => { setEmail(event.target.value); setErrors({}) }}
        />
      </Field>
      {errors.form ? <p role="alert" className="text-[13px] text-status-error">{errors.form}</p> : null}
      <Button type="submit" size="console" aria-disabled={!changed || saving} className="w-fit aria-disabled:cursor-not-allowed aria-disabled:opacity-50">
        {saving ? <Loader2 className="animate-spin" aria-hidden="true" /> : null}
        Save
      </Button>
    </form>
  )
}

/** The owner's own page: name, email, password, and the browsers that are signed in. */
export function AccountPage() {
  const { user } = useUser()
  const queryClient = useQueryClient()
  const [changing, setChanging] = useState(false)
  const changeButton = useRef<HTMLButtonElement>(null)
  // The gate of the portal opens this page only for the owner.
  if (!user) return null

  return (
    <>
      <PageHeader title="Account" description="You are the one owner of this Hybro." />
      <div>
        <FormGroup2 title="Profile"><ProfileForm user={user} /></FormGroup2>
        <FormGroup2 title="Password">
          <div className="flex min-h-9 flex-wrap items-center justify-between gap-3.5">
            <span className="text-[13px] text-muted-foreground">Changing it signs out every other browser.</span>
            <Button ref={changeButton} variant="secondary" size="console" onClick={() => setChanging(true)}>Change password</Button>
          </div>
        </FormGroup2>
        <SignedInBrowsers />
      </div>
      {changing ? (
        <PasswordDialog
          email={user.primaryEmailAddress.emailAddress}
          onClose={() => setChanging(false)}
          onChanged={() => {
            setChanging(false)
            void queryClient.invalidateQueries({ queryKey: browsersQueryKey })
            toast.success('Password changed. Every other browser is signed out.')
          }}
          returnFocus={() => changeButton.current?.focus()}
        />
      ) : null}
    </>
  )
}
