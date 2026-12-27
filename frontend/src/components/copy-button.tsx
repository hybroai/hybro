'use client'

import type { ReactNode } from 'react'
import { Copy } from 'lucide-react'
import { toast } from 'sonner'
import { Button } from '@/components/ui/button'

/** Copies `value`, or what it reads. Without children it is a small icon, named by `label`. */
export function CopyButton({ value, label, children }: { value: string | (() => Promise<string>); label: string; children?: ReactNode }) {
  const copy = async () => {
    try {
      // Plain HTTP has no clipboard: both throw then, before anything is read.
      if (typeof value === 'string') await navigator.clipboard.writeText(value)
      // The write starts inside the click and waits for the read: after a wait Safari refuses it.
      else await navigator.clipboard.write([new ClipboardItem({ 'text/plain': value().then(text => new Blob([text], { type: 'text/plain' })) })])
      toast.success('Copied')
    } catch {
      toast.error("Couldn't copy")
    }
  }
  return children ? (
    <Button variant="secondary" size="console" aria-label={label} onClick={() => { void copy() }}>{children}</Button>
  ) : (
    <Button variant="ghost" size="iconSm" aria-label={label} className="-my-1 size-[26px] max-md:size-9" onClick={() => { void copy() }}>
      <Copy className="size-3.5" aria-hidden="true" />
    </Button>
  )
}
