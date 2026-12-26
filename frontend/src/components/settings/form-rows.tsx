import type { ReactNode } from 'react'

/** The look of a text field in these rows. */
export const FIELD_CLASS = 'rounded-lg border-0 px-[11px] aria-invalid:border md:text-[13.5px] max-md:h-11'

/** A row of a settings page: its name and help at the left, the fields at the right, one below the other on a phone. */
export function FormGroup2({ title, help, children }: { title: ReactNode; help?: string; children: ReactNode }) {
  return (
    <section className="grid max-w-[880px] gap-x-7 gap-y-3 border-b py-6 first:pt-1 last:border-b-0 md:grid-cols-[minmax(0,3fr)_minmax(0,7fr)]">
      <div>
        <h2 className="text-[15px] font-medium">{title}</h2>
        {help ? <p className="text-[13px] text-muted-foreground">{help}</p> : null}
      </div>
      <div className="flex min-w-0 flex-col gap-[18px]">{children}</div>
    </section>
  )
}

export const noteId = (id: string) => `${id}-note`

/** A field with its name above and a line below: the error, else the help. The field names that line with `noteId(id)`. */
export function Field({ id, label, help, error, children }: { id: string; label: string; help?: ReactNode; error?: ReactNode; children: ReactNode }) {
  return (
    <div className="flex min-w-0 flex-col gap-1.5">
      <label htmlFor={id} className="text-[13px] text-foreground/90">{label}</label>
      {children}
      {error ? <p id={noteId(id)} role="alert" className="text-[13px] text-status-error">{error}</p>
        : help ? <p id={noteId(id)} className="text-[12.5px] text-muted-foreground">{help}</p> : null}
    </div>
  )
}
