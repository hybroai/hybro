'use client'

import { useRef, useState, type ComponentProps } from 'react'
import { flushSync } from 'react-dom'
import { Check, Copy } from 'lucide-react'
import { Button } from '@/components/ui/button'

const capitalize = (text: string) => text[0].toUpperCase() + text.slice(1)

/**
 * Copying the texts of a page or a window, each with its own `id`. It says what
 * happened beside the text, because a toast is outside an open window. Without a
 * clipboard, as over plain HTTP, it selects the text; `show` then first puts the
 * real one in the place of a hidden one.
 */
export function useCopy(show?: () => void) {
  const [last, setLast] = useState<{ id: string; failed: boolean } | null>(null)
  const texts = useRef<Record<string, HTMLElement | null>>({})

  async function copy(id: string, value: string) {
    try {
      await navigator.clipboard.writeText(value)
      setLast({ id, failed: false })
    } catch {
      const text = texts.current[id]
      if (!text) return
      flushSync(() => {
        show?.()
        setLast({ id, failed: true })
      })
      text.focus()
      window.getSelection()?.selectAllChildren(text)
    }
  }
  const copied = (id: string) => last?.id === id && !last.failed

  return {
    /** Forgets what happened: call it when other text comes in the place of the copied one. */
    clear: () => setLast(null),
    /** The ref of the element that holds the text. */
    text: (id: string) => (element: HTMLElement | null) => { texts.current[id] = element },
    /** Copies `value`; `name` says what that is. */
    button: (id: string, value: string, name: string, more?: Pick<ComponentProps<typeof Button>, 'variant' | 'autoFocus' | 'aria-describedby' | 'children'>) => (
      <>
        <Button
          variant="secondary"
          size="console"
          aria-label={`Copy ${name}`}
          {...more}
          onClick={() => { void copy(id, value) }}
        >
          {copied(id) ? <Check aria-hidden="true" /> : <Copy aria-hidden="true" />}{more?.children ?? 'Copy'}
        </Button>
        {/* The icon says it to the eye. */}
        <span role="status" className="sr-only">{copied(id) ? `${capitalize(name)} copied` : null}</span>
      </>
    ),
    problem: (id: string) => last?.id === id && last.failed
      ? <p role="alert" className="mt-2 text-[13px] text-status-error">Couldn&apos;t copy. The text is selected, so you can copy it yourself.</p>
      : null,
  }
}

export type Copier = ReturnType<typeof useCopy>
