'use client'

import { LineTabs } from '@/components/line-tabs'
import { usePageOrigin } from '@/hooks/usePageOrigin'
import type { ClientView } from '@/lib/api/clients'
import { publicConfig } from '@/lib/config'
import { mcpUrl } from '@/lib/mcp'
import { clientSetups, TOKEN_PLACEHOLDER } from './client-setups'
import { httpExamples } from './http-examples'
import type { Copier } from './use-copy'

const HTTP = 'http'

/** What a program needs to use Hybro: one text for MCP, several requests for the HTTP API. */
export interface ProgramText {
  id: string
  title: string
  hint: string
  /** Names the box. */
  name: string
  text: string
}

export const PROGRAMS = [...clientSetups('').map(({ id, label }) => ({ id, label })), { id: HTTP, label: 'HTTP API' }]
export const FIRST_PROGRAM = PROGRAMS[0].id

/** The program whose setup a client sees first: the one it is named after, else the way it used last. */
export function programOf(client: ClientView): string {
  const named = PROGRAMS.find(({ label }) => label.toLowerCase() === client.name.trim().toLowerCase())
  return named?.id ?? (client.last_used_via === 'api' ? HTTP : FIRST_PROGRAM)
}

/** The address of Hybro for a program, and its texts with a token. */
export function useProgram(program: string) {
  const origin = usePageOrigin()
  const config = publicConfig()
  // An empty base URL means the API is served on this page's origin.
  const api = `${(config.api_base_url || origin).replace(/\/+$/, '')}${config.api_prefix}`
  const mcp = mcpUrl(origin)
  const isHttp = program === HTTP
  return {
    isHttp,
    address: isHttp ? api : mcp,
    texts: (token?: string): ProgramText[] => {
      if (isHttp) return httpExamples(api, token).map(example => ({ ...example, name: example.title }))
      return clientSetups(mcp, token).filter(({ id }) => id === program).map(({ id, label, hint, snippet }) => ({
        id, hint, text: snippet, name: `${label} setup`, title: `Add Hybro to ${id === 'other' ? 'another program' : label}`,
      }))
    },
  }
}

export function ProgramTabs({ program, onProgram, className, children }: {
  program: string
  onProgram: (program: string) => void
  className?: string
  children: React.ReactNode
}) {
  return <LineTabs label="Program" tabs={PROGRAMS} value={program} onChange={onProgram} className={className}>{children}</LineTabs>
}

/** A text with its hint and Copy, which copies `value`: the text with the real token when that is hidden. */
export function Snippet({ copy, id, name, hint, text, value = text }: Omit<ProgramText, 'title'> & { copy: Copier; value?: string }) {
  return (
    <div>
      <div className="mt-3 mb-2 flex items-center gap-3">
        <span className="min-w-0 flex-1 text-[13px] text-muted-foreground wrap-anywhere">{hint}</span>
        {copy.button(id, value, name)}
      </div>
      <pre
        ref={copy.text(id)}
        tabIndex={0}
        aria-label={name}
        className="rounded-lg bg-card p-3.5 font-mono text-xs leading-[1.6] whitespace-pre-wrap text-foreground/90 wrap-anywhere in-[[role=dialog]]:bg-background"
      >
        {text}
      </pre>
      {copy.problem(id)}
    </div>
  )
}

/** The program tabs with one text each. While `token` is hidden, `shown` stands in its place. */
export function ProgramSetup({ copy, program, onProgram, token = TOKEN_PLACEHOLDER, shown = token }: {
  copy: Copier
  program: string
  onProgram: (program: string) => void
  token?: string
  shown?: string
}) {
  const { isHttp, texts } = useProgram(program)
  // Of the requests, the one that gives an agent work.
  const at = isHttp ? 1 : 0
  const change = (next: string) => {
    copy.clear()
    onProgram(next)
  }
  return (
    <ProgramTabs program={program} onProgram={change}>
      <Snippet key={program} copy={copy} {...texts(shown)[at]} value={texts(token)[at].text} />
    </ProgramTabs>
  )
}
